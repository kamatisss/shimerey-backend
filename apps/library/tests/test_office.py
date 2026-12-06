"""Office: overview, analytics, reports, staff queues, activity log, business profile, backups, settings."""
import os
from datetime import timedelta
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
import io
import tempfile
from django.test import override_settings, TransactionTestCase
from apps.library.models import InventoryItem
from .helpers import MoneyControlBase, TEMP_MEDIA, datetime_date


class IncomeAnalyticsTests(APITestCase):
    def setUp(self):
        from django.utils import timezone
        from apps.library.models import (
            InventoryItem, Order, OrderItem, ServiceBooking, GardenDesign, ProjectTracker,
        )
        self.admin = User.objects.create_superuser(username='admin', password='password123')
        self.customer = User.objects.create_user(username='cust', password='password123')
        self.url = reverse('income-analytics')
        today = timezone.localdate()

        plant = InventoryItem.objects.create(name="Hibiscus", category="plant", unit_price=300)
        order_kwargs = dict(user=self.customer, customer_name='C', customer_email='c@example.com',
                            customer_address='Addr')
        delivered = Order.objects.create(total_price=750, status='Delivered', **order_kwargs)
        OrderItem.objects.create(order=delivered, item=plant, quantity=2, price_at_booking=300)
        Order.objects.create(total_price=1000, status='Pending', **order_kwargs)      # pipeline
        Order.objects.create(total_price=5000, status='Cancelled', **order_kwargs)    # excluded

        design = GardenDesign.objects.create(name='D', total_cost=8000)
        ServiceBooking.objects.create(user=self.customer, service_type='hardscaping',
                                      scheduled_date=today, status='Finished', design=design)
        priced = ServiceBooking.objects.create(user=self.customer, service_type='maintenance',
                                               scheduled_date=today, status='Completed', design=design)
        ProjectTracker.objects.create(booking=priced, total_price=12000)  # tracker price wins over design
        ServiceBooking.objects.create(user=self.customer, service_type='consultation',
                                      scheduled_date=today + timedelta(days=7), status='Pending')  # unpriced pipeline

    def _get(self, **params):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.admin).access_token}')
        return self.client.get(self.url, params)

    def test_requires_superuser(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.customer).access_token}')
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)

    def test_top_customers_are_who_paid_most_in_the_range(self):
        # The dashboard's "Top customers": the Reports "Money in" rows, after refunds, grouped by name
        from django.utils import timezone
        from apps.library.models import Order, ProjectPayment, ProjectTracker
        now = timezone.now()
        self.customer.first_name, self.customer.last_name = 'Liza', 'Bautista'
        self.customer.save()
        tracker = ProjectTracker.objects.get(total_price=12000)
        ProjectPayment.objects.create(project=tracker, amount=9000, method='cash', paid_at=now)          # 1 project
        shop = dict(user=None, customer_email='a@example.com', customer_address='Addr')
        Order.objects.create(customer_name='Ana Cruz', total_price=2000, payment_method='cod', status='Delivered',
                             delivered_at=now, **shop)
        Order.objects.create(customer_name='ana cruz ', total_price=500, payment_method='online', status='Paid',
                             payment_status='Paid', paid_at=now, **shop)                               # same person
        Order.objects.create(customer_name='Ben Reyes', total_price=3000, payment_method='online', status='Cancelled',
                             payment_status='Refunded', paid_at=now, refunded_at=now, **shop)         # paid, then refunded
        Order.objects.create(customer_name='Old Timer', total_price=99000, payment_method='cod', status='Delivered',
                             delivered_at=now - timedelta(days=60), **shop)                           # outside 30 days
        top = self._get(range='30d').data['top_customers']
        self.assertEqual([(c['name'], c['amount'], c['projects'], c['orders']) for c in top],
                         [('Liza Bautista', 9000.0, 1, 0), ('Ana Cruz', 2500.0, 0, 2)])
        self.assertIn('Old Timer', [c['name'] for c in self._get(range='12m').data['top_customers']])

    def test_invalid_range(self):
        self.assertEqual(self._get(range='5y').status_code, status.HTTP_400_BAD_REQUEST)

    def test_revenue_definitions(self):
        data = self._get(range='30d').data
        self.assertEqual(data['ecommerce']['earned'], 750.0)
        self.assertEqual(data['ecommerce']['pipeline'], 1000.0)
        self.assertEqual(data['ecommerce']['cancelled_count'], 1)
        self.assertEqual(data['landscape']['earned'], 20000.0)  # 8000 design + 12000 tracker
        self.assertEqual(data['landscape']['pipeline_count'], 1)  # future-dated booking still counts
        self.assertEqual(data['landscape']['unpriced_count'], 1)
        self.assertEqual(sum(t['landscape'] for t in data['trend']), 20000.0)
        self.assertEqual(sum(t['ecommerce'] for t in data['trend']), 750.0)
        # Category breakdown is item sales, excluding the shipping fee
        self.assertEqual(data['ecommerce_by_category'], [{'label': 'Plants', 'value': 600.0}])
        self.assertEqual(data['landscape_by_service'][0], {'label': 'Maintenance', 'value': 12000.0, 'count': 1})

    def test_completion_rate_leaves_out_work_not_due_yet(self):
        # 2 finished today + 1 pending next week: the pending one isn't due, so 2 of 2 are done
        data = self._get(range='30d').data
        self.assertEqual(data['landscape']['completion_rate'], 100.0)
        self.assertEqual(data['landscape']['open_due_count'], 0)
        self.assertEqual(data['landscape']['pipeline_count'], 1)            # still in the pipeline
        # e-commerce: 1 delivered, 1 pending, 1 cancelled, all placed today → 1 of 3
        self.assertEqual(data['ecommerce']['completion_rate'], 33.3)
        self.assertEqual(data['ecommerce']['open_due_count'], 1)

    def test_pipeline_is_everything_open_now_whatever_the_range(self):
        from django.utils import timezone
        from apps.library.models import ServiceBooking
        ServiceBooking.objects.create(user=self.customer, service_type='maintenance',
                                      scheduled_date=timezone.localdate() - timedelta(days=60), status='Installing')
        short, long = self._get(range='30d').data, self._get(range='12m').data
        self.assertEqual(short['landscape']['pipeline_count'], 2)   # the 60-day-old job is still open now
        self.assertEqual(short['landscape']['pipeline'], long['landscape']['pipeline'])

    def test_orders_count_on_their_manila_day(self):
        import datetime
        from django.utils import timezone
        from apps.library.models import Order
        # 7:30 AM Manila on the 1st of last month = 23:30 UTC on the last day of the month before
        first = (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(day=1)
        manila = timezone.get_current_timezone()
        placed = timezone.make_aware(datetime.datetime.combine(first, datetime.time(7, 30)), manila)
        o = Order.objects.create(user=self.customer, customer_name='C', customer_email='c@example.com',
                                 customer_address='Addr', total_price=999, status='Delivered')
        Order.objects.filter(pk=o.pk).update(created_at=placed)
        trend = {t['period']: t for t in self._get(range='12m').data['trend']}
        self.assertEqual(trend[first.isoformat()]['ecommerce'], 999.0)

    def test_trend_marks_partial_periods(self):
        from django.utils import timezone
        today = timezone.localdate()
        data = self._get(range='12m').data
        first, last = data['trend'][0], data['trend'][-1]
        self.assertEqual(first['from'], data['start'])
        self.assertEqual(last['to'], today.isoformat())
        self.assertEqual(first['partial'], data['start'][8:] != '01')       # starts mid-month → partial
        self.assertEqual(last['partial'], (today + timedelta(days=1)).day != 1)  # month not over → partial
        self.assertTrue(all(not t['partial'] for t in data['trend'][1:-1]))  # whole months in between
        week = self._get(range='30d').data['trend']
        self.assertTrue(all(t['partial'] == (t['from'] != t['period'] or
                                             t['to'] != (datetime_date(t['period']) + timedelta(days=6)).isoformat())
                            for t in week))


class StaffWorkQueueTests(APITestCase):
    """Order status rules, paged/filtered staff queues and their badge counts."""

    def setUp(self):
        from apps.library.models import StaffProfile, InventoryItem
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw', first_name='Maria')
        self.plant = InventoryItem.objects.create(name='Fern', category='plant', unit_price=500, stock_quantity=10)
        self._as(self.office)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _order(self, method='cod', status='Pending', payment_status='Pending', name='Buyer', qty=0):
        from apps.library.models import Order, OrderItem
        order = Order.objects.create(user=self.customer, customer_name=name, customer_email='b@example.com',
                                     customer_address='Lucena', total_price=500, payment_method=method,
                                     status=status, payment_status=payment_status)
        if qty:
            OrderItem.objects.create(order=order, item=self.plant, quantity=qty, price_at_booking=500)
        return order

    def _set(self, order, **data):
        return self.client.patch(f'/api/orders/{order.id}/update_status/', data, format='json')

    # ── order status rules ──────────────────────────────────────────────────
    def test_unpaid_online_order_cannot_be_shipped(self):
        order = self._order(method='online')
        r = self._set(order, status='Shipped')
        self.assertEqual(r.status_code, 400)
        self.assertIn('not been paid', r.data['error'])
        self.assertEqual(self.client.get('/api/orders/').data[0]['next_statuses'], ['Cancelled'])
        paid = self._order(method='online', status='Paid', payment_status='Paid')
        self.assertEqual(self._set(paid, status='Shipped').status_code, 200)

    def test_cod_moves_one_step_at_a_time_and_is_paid_on_delivery(self):
        order = self._order()
        self.assertEqual(self._set(order, status='Delivered').status_code, 400)  # skipped shipping
        for step in ('Shipped', 'Out for Delivery', 'Delivered'):
            self.assertEqual(self._set(order, status=step).status_code, 200, step)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('Delivered', 'Paid'))
        self.assertEqual(self._set(order, status='Cancelled').status_code, 400)  # final

    def test_cancelling_a_paid_online_order_flags_a_refund(self):
        order = self._order(method='online', status='Paid', payment_status='Paid', qty=2)
        # As checkout leaves it: 2 held for the order, 10 still for sale (inventory.py)
        type(order).objects.filter(pk=order.pk).update(stock_state='reserved')
        order.refresh_from_db()
        type(self.plant).objects.filter(pk=self.plant.pk).update(reserved_quantity=2)
        self.assertEqual(self._set(order, payment_status='Refunded').status_code, 400)  # not cancelled yet
        r = self._set(order, status='Cancelled')
        self.assertTrue(r.data['needs_refund'])
        self.plant.refresh_from_db()
        self.assertEqual(self.plant.stock_quantity, 12)
        self.assertEqual(self._set(order, status='Cancelled').status_code, 200)  # repeat: no double restock
        self.plant.refresh_from_db()
        self.assertEqual(self.plant.stock_quantity, 12)
        self.assertEqual(self.client.get('/api/orders/counts/').data['needs_refund'], 1)
        r = self._set(order, payment_status='Refunded')
        self.assertFalse(r.data['needs_refund'])
        self.assertEqual(self.client.get('/api/orders/counts/').data['needs_refund'], 0)

    def test_payment_status_is_not_set_by_hand(self):
        order = self._order(method='online')
        self.assertEqual(self._set(order, payment_status='Paid').status_code, 400)

    def test_field_crew_only_handle_the_delivery_run(self):
        order = self._order(status='Shipped')
        self._as(self.crew)
        self.assertEqual(self._set(order, status='Delivered').status_code, 404)  # not given to them
        order.delivery_crew = self.crew
        order.save()
        self.assertEqual(self._set(order, status='Cancelled').status_code, 400)
        self.assertEqual(self._set(order, status='Out for Delivery').status_code, 200)
        self.assertEqual(self._set(order, status='Delivered').status_code, 200)

    # ── order queues ────────────────────────────────────────────────────────
    def test_order_queues_paging_and_search(self):
        from apps.library.models import Order
        from django.utils import timezone
        old = self._order(name='Old Cod')
        Order.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=3))
        self._order(method='online', status='Paid', payment_status='Paid', name='Paid Online')
        self._order(method='online', name='Unpaid Online')
        self._order(status='Shipped', name='On The Truck')
        for i in range(30):
            self._order(status='Delivered', payment_status='Paid', name=f'Done {i}')

        self.assertIsInstance(self.client.get('/api/orders/').data, list)  # unpaged callers unchanged
        r = self.client.get('/api/orders/', {'queue': 'to_pack', 'page': 1})
        self.assertEqual([o['customer_name'] for o in r.data['results']], ['Old Cod', 'Paid Online'])  # oldest first
        r = self.client.get('/api/orders/', {'queue': 'history', 'page': 2})
        self.assertEqual((r.data['count'], r.data['pages'], r.data['page'], len(r.data['results'])), (30, 2, 2, 5))
        r = self.client.get('/api/orders/', {'q': f'#{old.id}', 'page': 1})
        self.assertEqual([o['id'] for o in r.data['results']], [old.id])
        r = self.client.get('/api/orders/', {'q': 'truck', 'payment': 'cod', 'page': 1})
        self.assertEqual(r.data['count'], 1)

        counts = self.client.get('/api/orders/counts/').data
        self.assertEqual((counts['to_pack'], counts['awaiting_payment'], counts['in_transit'],
                          counts['cod_to_collect'], counts['history']), (2, 1, 1, 1, 30))
        self._as(self.customer)
        self.assertEqual(self.client.get('/api/orders/counts/').status_code, 403)

    def test_counts_report_new_arrivals(self):
        first = self._order()
        seen = self.client.get('/api/orders/counts/').data['latest_id']
        self.assertEqual(seen, first.id)
        self.assertEqual(self.client.get('/api/orders/counts/', {'since': seen}).data['new'], 0)
        self._order()
        self._order()
        self.assertEqual(self.client.get('/api/orders/counts/', {'since': seen}).data['new'], 2)
        self.assertNotIn('new', self.client.get('/api/orders/counts/', {'since': 'x'}).data)

    def test_csv_exports_follow_filters_and_defuse_formulas(self):
        from apps.library.models import ServiceBooking
        self._order(name='=HYPERLINK("http://evil")', qty=2)
        self._order(method='online', status='Paid', payment_status='Paid', name='Online Ana')
        r = self.client.get('/api/orders/export/', {'payment': 'cod'})
        self.assertEqual(r.status_code, 200)
        self.assertIn('attachment; filename="orders-', r['Content-Disposition'])
        text = b''.join(r.streaming_content).decode('utf-8-sig')
        lines = text.strip().splitlines()
        self.assertEqual(len(lines), 2)  # header + the one COD order
        self.assertIn('\'=HYPERLINK', lines[1])  # neutralised, shows as text in Excel
        self.assertIn('2x Fern', lines[1])

        b = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Pending',
                                          scheduled_date='2026-11-03', contact_number='09171234567')
        b.assigned_crew.add(self.crew)
        r = self.client.get('/api/bookings/export/', {'queue': 'awaiting'})
        rows = b''.join(r.streaming_content).decode('utf-8-sig').strip().splitlines()
        self.assertEqual(rows[0].split(',')[:3], ['Booking #', 'Service', 'Visit date'])
        self.assertTrue(rows[1].startswith(f'{b.id},Softscape / Planting Services,2026-11-03'))
        self.assertIn('09171234567', rows[1])

        self._as(self.crew)
        self.assertEqual(self.client.get('/api/orders/export/').status_code, 403)
        self.assertEqual(self.client.get('/api/bookings/export/').status_code, 403)

    def test_crew_delivery_run(self):
        from apps.library.models import Notification, StaffProfile
        other = User.objects.create_user(username='crew2', password='pw', is_staff=True)
        StaffProfile.objects.create(user=other, role='FIELD_CREW')
        cod = self._order(name='Cod Ana')
        paid = self._order(method='online', status='Paid', payment_status='Paid', name='Paid Ben')
        not_mine = self._order(name='Other Crew')
        unpaid = self._order(method='online', name='Unpaid')

        # Office ships two orders with this crew member in one go; they get told what to collect
        r = self.client.post('/api/orders/bulk_status/', {'ids': [cod.id, paid.id], 'status': 'Shipped', 'delivery_crew': self.crew.id},
                             format='json')
        self.assertEqual(r.data['updated'], [cod.id, paid.id])
        self.assertIn('Collect ₱500.00 cash', Notification.objects.get(user=self.crew, message__contains=f'#{cod.id} ').message)
        self.client.post(f'/api/orders/{not_mine.id}/assign_delivery/', {'crew_id': other.id}, format='json')
        self.assertEqual(self.client.post(f'/api/orders/{unpaid.id}/assign_delivery/', {'crew_id': self.office.id},
                                          format='json').status_code, 400)  # not crew

        self._as(self.crew)
        self.assertEqual({o['id'] for o in self.client.get('/api/orders/').data}, {cod.id, paid.id})  # only their own
        run = self.client.get('/api/orders/my_deliveries/').data
        self.assertEqual([o['id'] for o in run['active']], [cod.id, paid.id])
        # Can't touch someone else's delivery, alone or in bulk
        self.assertEqual(self._set(not_mine, status='Out for Delivery').status_code, 404)
        r = self.client.post('/api/orders/bulk_status/', {'ids': [not_mine.id], 'status': 'Out for Delivery'}, format='json')
        self.assertEqual(r.data['updated'], [])
        self.assertEqual(self.client.post('/api/orders/bulk_status/', {'ids': [cod.id], 'status': 'Delivered', 'delivery_crew': other.id},
                                          format='json').status_code, 403)

        self._set(cod, status='Out for Delivery')
        self._set(cod, status='Delivered')
        cod.refresh_from_db()
        self.assertEqual((cod.payment_status, cod.delivered_by_id), ('Paid', self.crew.id))
        self.assertIsNotNone(cod.delivered_at)
        run = self.client.get('/api/orders/my_deliveries/').data
        self.assertEqual(([o['id'] for o in run['active']], [o['id'] for o in run['delivered_today']], run['cash_today']),
                         ([paid.id], [cod.id], '500.00'))

        # Customer not home: the office hears about it, the order stays on the run
        self.assertEqual(self.client.post(f'/api/orders/{paid.id}/report_problem/', {}, format='json').status_code, 400)
        self.client.post(f'/api/orders/{paid.id}/report_problem/', {'reason': 'Customer not home', 'note': 'Gate locked'}, format='json')
        msg = Notification.objects.filter(user=self.office).latest('id').message
        self.assertIn(f'order #{paid.id}', msg)
        self.assertIn('Customer not home', msg)
        paid.refresh_from_db()
        self.assertEqual(paid.status, 'Shipped')

    def test_bulk_ship_follows_the_same_rules(self):
        ready = [self._order(), self._order(method='online', status='Paid', payment_status='Paid')]
        unpaid = self._order(method='online')
        r = self.client.post('/api/orders/bulk_status/', {'ids': [o.id for o in ready] + [unpaid.id, 99999], 'status': 'Shipped'},
                             format='json')
        self.assertEqual(r.data['updated'], [o.id for o in ready])
        self.assertEqual({f['id'] for f in r.data['failed']}, {unpaid.id, 99999})
        unpaid.refresh_from_db()
        self.assertEqual(unpaid.status, 'Pending')
        self.assertEqual(self.client.post('/api/orders/bulk_status/', {'ids': 'x', 'status': 'Shipped'}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/orders/bulk_status/', {'ids': [1], 'status': 'Teleported'}, format='json').status_code, 400)
        self._as(self.customer)
        self.assertEqual(self.client.post('/api/orders/bulk_status/', {'ids': [ready[0].id], 'status': 'Delivered'},
                                          format='json').status_code, 403)

    def test_pick_list_totals_items_across_orders(self):
        from apps.library.models import InventoryItem, OrderItem
        rock = InventoryItem.objects.create(name='Rock', category='hardscape', unit_price=100, stock_quantity=50)
        a = self._order(qty=2)
        b = self._order(method='online', status='Paid', payment_status='Paid', qty=3)
        OrderItem.objects.create(order=b, item=rock, quantity=4, price_at_booking=100)
        self._order(method='online', qty=9)  # unpaid: not in "to pack"

        data = self.client.get('/api/orders/pick_list/').data  # default: everything to pack
        self.assertEqual(data['order_count'], 2)
        self.assertEqual({i['name']: (i['quantity'], i['orders']) for i in data['items']},
                         {'Fern': (5, [a.id, b.id]), 'Rock': (4, [b.id])})
        self.assertEqual([o['id'] for o in data['orders']], [a.id, b.id])
        only_b = self.client.get('/api/orders/pick_list/', {'ids': str(b.id)}).data
        self.assertEqual(only_b['order_count'], 1)
        # Order rows show the product picture the shop uses
        self.plant.image_url = 'https://img.test/fern.jpg'
        self.plant.save()
        row = self.client.get('/api/orders/', {'queue': 'to_pack', 'page': 1}).data['results'][0]
        self.assertEqual(row['items'][0]['item_image'], 'https://img.test/fern.jpg')

    # ── booking queues ──────────────────────────────────────────────────────
    def test_booking_queues_counts_and_dates(self):
        from apps.library.models import ServiceBooking
        import datetime
        today = datetime.date.today()

        def make(status, days=0):
            return ServiceBooking.objects.create(
                user=self.customer, service_type='Softscape', status=status,
                scheduled_date=today + datetime.timedelta(days=days), service_address='Lucena')

        make('Pending', 5)
        make('Pending', 1)
        unassigned = make('Preparing')
        make('Installing').assigned_crew.add(self.crew)
        make('For Review', -1)
        make('Finished', -10)

        counts = self.client.get('/api/bookings/counts/').data
        self.assertEqual({k: counts[k] for k in ('awaiting', 'dispatch', 'active', 'review', 'completed', 'today', 'all')},
                         {'awaiting': 2, 'dispatch': 1, 'active': 1, 'review': 1, 'completed': 1, 'today': 2, 'all': 6})
        r = self.client.get('/api/bookings/', {'queue': 'awaiting', 'page': 1})
        self.assertEqual([b['scheduled_date'] for b in r.data['results']],
                         [str(today + datetime.timedelta(days=1)), str(today + datetime.timedelta(days=5))])  # soonest first
        r = self.client.get('/api/bookings/', {'queue': 'dispatch', 'page': 1})
        self.assertEqual([b['id'] for b in r.data['results']], [unassigned.id])
        r = self.client.get('/api/bookings/', {'from': str(today), 'to': str(today), 'page': 1})
        self.assertEqual(r.data['count'], 2)
        self.assertEqual(self.client.get('/api/bookings/', {'q': 'maria', 'page': 1}).data['count'], 6)
        self._as(self.crew)  # crew counts only cover their own jobs
        self.assertEqual(self.client.get('/api/bookings/counts/').data['all'], 1)
        self.assertIsInstance(self.client.get('/api/bookings/').data, list)

    def test_startable_lists_only_jobs_that_can_be_clocked_in_to(self):
        from django.utils import timezone
        from apps.library.models import ServiceBooking
        today = timezone.localdate()

        def make(status, days=0):
            return ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status=status,
                                                 scheduled_date=today + timedelta(days=days))
        due = make('Preparing')
        late = make('Preparing', -2)
        going = make('Installing', 3)
        for status, days in (('Preparing', 1), ('Pending', 0), ('For Review', 0), ('Finished', 0), ('Cancelled', 0)):
            make(status, days)
        ids = {b['id'] for b in self.client.get('/api/bookings/', {'startable': '1'}).data}
        self.assertEqual(ids, {due.id, late.id, going.id})      # the same rule as field_work.start_job_error

    def test_dispatch_schedule_shows_who_is_where(self):
        from apps.library.models import ServiceBooking
        import datetime
        monday = datetime.date(2026, 11, 2)
        job = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Preparing',
                                            scheduled_date=monday, preferred_time='morning', service_address='Lucena')
        job.assigned_crew.add(self.crew)
        ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Pending',
                                      scheduled_date=monday + datetime.timedelta(days=2))
        ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Cancelled', scheduled_date=monday)
        ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Pending',
                                      scheduled_date=monday + datetime.timedelta(days=9))  # next week

        week = {'from': '2026-11-02', 'to': '2026-11-08'}
        data = self.client.get('/api/bookings/schedule/', week).data
        self.assertEqual([c['id'] for c in data['crew']], [self.crew.id])
        self.assertEqual([(b['id'], b['crew']) for b in data['bookings']][0], (job.id, [self.crew.id]))
        self.assertEqual(len(data['bookings']), 2)  # cancelled and next week left out
        self.assertEqual(self.client.get('/api/bookings/schedule/', {'from': '2026-11-08', 'to': '2026-11-02'}).status_code, 400)
        self.assertEqual(self.client.get('/api/bookings/schedule/', {'from': '2026-01-01', 'to': '2026-12-31'}).status_code, 400)
        self._as(self.crew)
        self.assertEqual(self.client.get('/api/bookings/schedule/', week).status_code, 403)


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class QueueSectionsTests(APITestCase):
    """The staff queues grouped by when (work_queues.with_sections, ?grouped=1): today first, late work under a red
    header (folded when there's a lot of it), history newest first with the old part folded; right across pages."""

    setUp = StaffWorkQueueTests.setUp
    _as = StaffWorkQueueTests._as
    _order = StaffWorkQueueTests._order

    def _booking(self, days, status='Pending'):
        from django.utils import timezone
        from apps.library.models import ServiceBooking
        return ServiceBooking.objects.create(user=self.customer, service_type='maintenance', status=status,
                                             scheduled_date=timezone.localdate() + __import__('datetime').timedelta(days=days),
                                             service_address='Lucena')

    def _get(self, url, **params):
        r = self.client.get(url, {'page': 1, 'page_size': 25, 'grouped': 1, **params})
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def test_bookings_to_confirm_show_today_first_and_fold_a_pile_of_overdue(self):
        late = [self._booking(-d) for d in range(1, 7)]     # 6 overdue: more than OVERDUE_FOLD (5)
        today, tomorrow, soon, later = self._booking(0), self._booking(1), self._booking(4), self._booking(20)
        d = self._get('/api/bookings/', queue='awaiting')
        self.assertEqual([(s['key'], s['count'], s['open']) for s in d['sections']], [
            ('overdue', 6, False), ('today', 1, True), ('tomorrow', 1, True), ('week', 1, True), ('later', 1, False)])
        self.assertEqual(d['sections'][0]['tone'], 'red')
        self.assertEqual([(b['id'], b['section']) for b in d['results']],
                         [(today.id, 'today'), (tomorrow.id, 'tomorrow'), (soon.id, 'week')])
        self.assertEqual(d['count'], 3)                       # the folded sections aren't fetched
        # Opening the overdue section: soonest first inside it (the longest overdue on top)
        d = self._get('/api/bookings/', queue='awaiting', show='overdue,today')
        self.assertEqual([b['id'] for b in d['results']], [b.id for b in reversed(late)] + [today.id])
        self.assertEqual(self._get('/api/bookings/', queue='awaiting', show='none')['results'], [])
        # A few overdue stay open (nothing hides them)
        for b in late[:3]:
            b.delete()
        self.assertTrue(self._get('/api/bookings/', queue='awaiting')['sections'][0]['open'])
        # Without ?grouped the list is exactly as before
        plain = self.client.get('/api/bookings/', {'page': 1, 'queue': 'awaiting'}).data
        self.assertNotIn('sections', plain)
        self.assertNotIn('section', plain['results'][0])

    def test_all_bookings_are_centred_on_today_and_finished_work_reads_newest_first(self):
        old_done = self._booking(-40, 'Finished')
        last_week = self._booking(-3, 'Finished')
        late = self._booking(-2, 'Preparing')                 # open and past: overdue
        today, ahead = self._booking(0, 'Preparing'), self._booking(3, 'Pending')
        d = self._get('/api/bookings/', show='overdue,today,week,past')
        self.assertEqual([b['id'] for b in d['results']], [late.id, today.id, ahead.id, last_week.id, old_done.id])
        self.assertEqual([b['section'] for b in d['results']], ['overdue', 'today', 'week', 'past', 'past'])
        done = self._get('/api/bookings/', queue='completed')
        self.assertEqual({s['key']: (s['count'], s['open']) for s in done['sections']}['older'], (1, False))
        self.assertEqual([b['id'] for b in done['results']], [last_week.id])

    def test_orders_to_pack_oldest_first_under_waiting_and_history_folds_the_old(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.models import Order
        now = timezone.now()
        old, newer = self._order(), self._order()
        Order.objects.filter(pk=old.pk).update(created_at=now - timedelta(days=3))
        d = self._get('/api/orders/', queue='to_pack')
        self.assertEqual([(s['key'], s['count'], s['tone']) for s in d['sections']],
                         [('waiting', 1, 'red'), ('yesterday', 0, ''), ('today', 1, '')])
        self.assertEqual([(o['id'], o['section']) for o in d['results']], [(old.id, 'waiting'), (newer.id, 'today')])
        gone = self._order(status='Delivered', payment_status='Paid')
        Order.objects.filter(pk=gone.pk).update(created_at=now - timedelta(days=90))
        recent = self._order(status='Delivered', payment_status='Paid')
        h = self._get('/api/orders/', queue='history')
        self.assertEqual({s['key']: (s['count'], s['open']) for s in h['sections']}['older'], (1, False))
        self.assertEqual([o['id'] for o in h['results']], [recent.id])


class BusinessOverviewTests(APITestCase):
    """Owner overview: today's numbers and the attention list (same rules as the staff queues)."""

    def setUp(self):
        from django.utils import timezone
        from apps.library.models import (
            Attendance, InventoryItem, Order, ProjectTracker, ServiceBooking, StaffProfile,
        )
        self.owner = User.objects.create_superuser(username='owner', password='pw', email='o@example.com')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw')
        now = timezone.now()
        Order.objects.create(user=self.customer, customer_name='A', customer_email='a@x.com', total_price=1000,
                             payment_method='cod', status='Pending')                                  # to pack
        Order.objects.create(user=self.customer, customer_name='B', customer_email='b@x.com', total_price=2500,
                             payment_method='online', payment_status='Paid', status='Paid', paid_at=now)   # to pack, paid today
        Order.objects.create(user=self.customer, customer_name='C', customer_email='c@x.com', total_price=700,
                             payment_method='cod', status='Delivered', payment_status='Paid', delivered_at=now)   # cash today
        ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Pending',
                                      scheduled_date=timezone.localdate())                            # to confirm, today
        done = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Finished', scheduled_date='2026-10-01')
        ProjectTracker.objects.create(booking=done, total_price=40000, remaining_balance=15000)        # unpaid balance
        InventoryItem.objects.create(name='Fern', category='plant', unit_price=50, stock_quantity=3, reorder_level=5)
        InventoryItem.objects.create(name='Palm', category='plant', unit_price=500, stock_quantity=3, reorder_level=5, is_active=False)
        Attendance.objects.create(staff=self.crew, clock_in_time=now)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def test_today_and_attention(self):
        self._as(self.owner)
        r = self.client.get('/api/admin/overview/')
        self.assertEqual(r.status_code, 200)
        t = r.data['today']
        self.assertEqual((t['orders'], t['orders_value'], t['visits'], t['crew_on_shift']), (3, 4200.0, 1, 1))
        self.assertEqual(t['money_received'], 3200.0)                         # ₱2,500 online + ₱700 cash
        attention = {a['key']: a for a in r.data['attention']}
        self.assertEqual(attention['to_pack']['count'], 2)
        self.assertEqual(attention['to_pack']['link'], '/staff-dashboard?tab=orders&queue=to_pack')
        self.assertEqual(attention['awaiting']['count'], 1)
        self.assertEqual(attention['low_stock']['count'], 1)                  # archived items don't count
        self.assertIn('15,000', attention['unpaid']['hint'])
        self.assertNotIn('needs_refund', attention)                          # empty queues are left out

    def test_office_only(self):
        self._as(self.crew)
        self.assertEqual(self.client.get('/api/admin/overview/').status_code, 403)
        self._as(self.customer)
        self.assertEqual(self.client.get('/api/admin/overview/').status_code, 403)

    def test_owner_notifications_open_the_item(self):
        from apps.library import notifications
        from apps.library.models import Notification, ServiceBooking
        b = ServiceBooking.objects.filter(status='Pending').first()
        notifications.booking_new(b)
        self.assertEqual(Notification.objects.get(user=self.owner).link, f'/staff-dashboard?tab=bookings&queue=all&open={b.id}')


class BusinessProfileTests(MoneyControlBase):
    def test_public_read_owner_write(self):
        from apps.library.models import ActivityLog
        r = self.client.get('/api/business/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['name'], 'Garden Studio')
        self.assertNotIn('updated_by', r.data)

        self._as(self.office)
        self.assertEqual(self.client.patch('/api/business/', {'phone': '+63 912 345 6789'}, format='json').status_code, 403)

        self._as(self.owner)
        r = self.client.patch('/api/business/', {'phone': '+63 912 345 6789', 'facebook': 'https://www.facebook.com/gardenstudio',
                                                 'founded_year': '2019'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['phone'], r.data['founded_year'], r.data['social']['facebook']),
                         ('+63 912 345 6789', 2019, 'https://www.facebook.com/gardenstudio'))
        self.assertTrue(ActivityLog.objects.filter(action='business_profile_changed').exists())

    def test_bad_values_are_refused(self):
        self._as(self.owner)
        r = self.client.patch('/api/business/', {'email': 'not-an-email', 'instagram': 'https://evil.example.com/x',
                                                 'name': '', 'founded_year': '1800'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(set(r.data), {'email', 'instagram', 'name', 'founded_year'})

    def test_emails_use_the_business_name(self):
        from apps.library import notifications
        from apps.library.models import BusinessProfile
        bp = BusinessProfile.current()
        bp.name = 'Halaman Gardens'
        bp.save()
        self.assertEqual(notifications.business_name(), 'Halaman Gardens')


class ActivityLogTests(MoneyControlBase):
    def test_owner_cannot_lock_themselves_out(self):
        self._as(self.owner)
        me = f'/api/users/{self.owner.id}/'
        for body in ({'is_active': False}, {'role': 'OFFICE_ADMIN'}, {'input_role': 'customer'}):
            r = self.client.patch(me, body, format='json')
            self.assertEqual(r.status_code, 400, body)
            self.assertIn('your own account', str(r.data))
        self.assertEqual(self.client.delete(me).status_code, 400)
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.is_active and self.owner.is_superuser)
        # Other accounts are managed as before
        self.assertEqual(self.client.patch(f'/api/users/{self.crew.id}/', {'is_active': False}, format='json').status_code, 200)

    def test_prices_roles_and_refunds_are_logged(self):
        from apps.library.models import ActivityLog, InventoryItem, Order
        item = InventoryItem.objects.create(name='Fern', category='plant', unit_price=50, stock_quantity=3)
        self._as(self.office)
        self.assertEqual(self.client.patch(f'/api/inventory/{item.id}/', {'unit_price': '65'}, format='json').status_code, 200)
        order = Order.objects.create(user=self.customer, customer_name='Ana', customer_email='a@x.com', total_price=900,
                                     payment_method='online', status='Paid', payment_status='Paid')
        self.assertEqual(self.client.patch(f'/api/orders/{order.id}/update_status/', {'status': 'Cancelled'},
                                           format='json').status_code, 200)
        r = self.client.patch(f'/api/orders/{order.id}/update_status/', {'payment_status': 'Refunded'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self._as(self.owner)
        self.assertEqual(self.client.patch(f'/api/users/{self.crew.id}/', {'role': 'OFFICE_ADMIN'}, format='json').status_code, 200)

        actions = list(ActivityLog.objects.values_list('action', flat=True))
        for a in ('price_changed', 'order_cancelled', 'order_refunded', 'role_changed'):
            self.assertIn(a, actions)
        price = ActivityLog.objects.get(action='price_changed')
        self.assertEqual(price.actor, self.office)
        self.assertIn('₱50.00 → ₱65.00', price.summary)
        self.assertIn('Field crew to Office admin', ActivityLog.objects.get(action='role_changed').summary)

        r = self.client.get('/api/admin/activity/?area=stock')
        self.assertEqual(r.status_code, 200)
        self.assertEqual([x['action'] for x in r.data['results']], ['price_changed'])
        self.assertEqual(r.data['results'][0]['actor'], 'office')

    def test_owner_only(self):
        self._as(self.office)
        self.assertEqual(self.client.get('/api/admin/activity/').status_code, 403)


class ReportsTests(MoneyControlBase):
    """Owner reports: money actually received, balances owed, crew output."""

    def setUp(self):
        super().setUp()
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.models import Attendance, ProjectTracker, ServiceBooking
        now = timezone.now()
        self.today = timezone.localdate()
        self._order(1000, method='online', paid_at=now)                         # shop online
        self._order(700, delivered_by=self.crew)                                 # shop cash (crew delivered)
        old = self.today - timedelta(days=45)
        self.job = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Finished', scheduled_date=old)
        self.job.assigned_crew.add(self.crew)
        self.tracker = ProjectTracker.objects.create(booking=self.job, total_price=40000, remaining_balance=40000)
        open_job = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Installing',
                                                 scheduled_date=self.today)
        open_job.assigned_crew.add(self.crew)
        ProjectTracker.objects.create(booking=open_job, total_price=9000, remaining_balance=9000)
        Attendance.objects.create(staff=self.crew, clock_in_time=now - timedelta(hours=8), clock_out_time=now)

    def test_office_payment_needs_a_method_and_becomes_a_record(self):
        from apps.library.models import ProjectPayment
        self._as(self.office)
        url = f'/api/projects/{self.tracker.id}/record-payment/'
        self.assertEqual(self.client.post(url, {'amount': '5000', 'method': 'online'}, format='json').status_code, 400)
        self.assertEqual(self.client.post(url, {'amount': '99999', 'method': 'bank'}, format='json').status_code, 400)
        r = self.client.post(url, {'amount': '15000', 'method': 'bank', 'remarks': 'BPI ref 123'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        p = ProjectPayment.objects.get()
        self.assertEqual((p.amount, p.method, p.received_by, p.note), (15000, 'bank', self.office, 'BPI ref 123'))
        self.tracker.refresh_from_db()
        self.assertEqual(self.tracker.remaining_balance, 25000)

    def test_online_payment_request_becomes_a_record(self):
        import secrets
        from apps.library import paymongo
        from apps.library.models import ProjectPayment, ProjectPaymentRequest
        req = ProjectPaymentRequest.objects.create(project=self.tracker, label='Downpayment', amount=10000,
                                                   token=secrets.token_urlsafe(32))
        paymongo.mark_project_request_paid(req, {'id': 'pay_1', 'attributes': {'amount': 1000000}})
        paymongo.mark_project_request_paid(req, {'id': 'pay_1', 'attributes': {'amount': 1000000}})  # webhook retry
        p = ProjectPayment.objects.get()
        self.assertEqual((p.method, p.amount, p.request_id), ('online', 10000, req.id))

    def test_money_in_by_channel_with_refunds(self):
        from apps.library.models import Order
        self._as(self.office)
        self.client.post(f'/api/projects/{self.tracker.id}/record-payment/', {'amount': '5000', 'method': 'cash'}, format='json')
        refunded = Order.objects.create(user=self.customer, customer_name='B', customer_email='b@x.com', total_price=300,
                                        payment_method='online', status='Cancelled', payment_status='Paid')
        self.client.patch(f'/api/orders/{refunded.id}/update_status/', {'payment_status': 'Refunded'}, format='json')
        refunded.refresh_from_db()
        self.assertIsNotNone(refunded.refunded_at)

        self.assertEqual(self.client.get('/api/reports/money/').status_code, 403)   # owner only
        self._as(self.owner)
        r = self.client.get('/api/reports/money/')
        self.assertEqual(r.status_code, 200)
        ch = {c['key']: c for c in r.data['channels']}
        self.assertEqual((ch['shop_online']['amount'], ch['shop_cash']['amount'], ch['project_office']['amount']), (1000, 700, 5000))
        self.assertEqual((r.data['received'], r.data['refunds']['amount'], r.data['net']), (6700, 300, 6400))
        self.assertEqual(r.data['days'][-1]['total'], 6700)
        self.assertEqual(r.data['office_methods'][0]['label'], 'Cash')
        # Overview "money received today" now includes office-recorded project payments
        self.assertEqual(self.client.get('/api/admin/overview/').data['today']['money_received'], 6700.0)

        csv_r = self.client.get('/api/reports/money/?export=csv')
        self.assertEqual(csv_r['Content-Type'], 'text/csv; charset=utf-8')
        body = csv_r.content.decode('utf-8-sig')
        self.assertIn('Projects · recorded by the office', body)
        self.assertIn('-300.00', body)

    def test_period_is_checked(self):
        self._as(self.owner)
        self.assertEqual(self.client.get('/api/reports/money/?from=2026-10-31&to=2026-10-01').status_code, 400)
        self.assertEqual(self.client.get('/api/reports/money/?from=2024-01-01&to=2026-10-01').status_code, 400)
        self.assertEqual(self.client.get('/api/reports/money/?from=oops').status_code, 400)

    def test_balances_are_aged(self):
        self._as(self.owner)
        r = self.client.get('/api/reports/balances/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.data['owed_total'], r.data['owed_count'], r.data['open_total']), (40000, 1, 9000))
        aging = {a['label']: a['amount'] for a in r.data['aging']}
        self.assertEqual(aging['31–60 days'], 40000)
        self.assertEqual(r.data['owed'][0]['days_since_job'], 45)
        self.assertEqual(r.data['cash_with_crew']['amount'], 700)
        self.assertIn(f'#{self.job.id}', self.client.get('/api/reports/balances/?export=csv').content.decode('utf-8-sig'))

    def test_crew_output(self):
        from datetime import timedelta
        self._as(self.owner)
        start = (self.today - timedelta(days=60)).isoformat()
        r = self.client.get(f'/api/reports/crew/?from={start}&to={self.today.isoformat()}')
        self.assertEqual(r.status_code, 200)
        row = r.data['crew'][0]
        self.assertEqual((row['name'], row['jobs_finished'], row['jobs_value'], row['jobs_open'], row['deliveries'],
                          row['cash_collected'], row['days_worked']), ('Eddie', 1, 40000, 1, 1, 700, 1))
        self.assertAlmostEqual(row['hours'], 8.0, places=1)


class BackupTests(TransactionTestCase):
    """manage.py backup_db / daily_maintenance: a compressed, checked copy; only the newest kept.
    (No wrapping transaction: SQLite can't snapshot a database another transaction holds locked.)"""

    def setUp(self):
        from apps.library.models import StaffProfile
        User.objects.create_superuser(username='owner', password='pw', email='o@example.com')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')

    def test_backup_is_a_working_copy_and_old_ones_are_pruned(self):
        from django.db import connection
        if connection.vendor != 'sqlite':
            self.skipTest('backup_db copies the SQLite file; on Postgres the database host keeps backups')
        import gzip
        import sqlite3
        import tempfile
        from pathlib import Path
        from apps.library.backups import backup_database
        dest = Path(tempfile.mkdtemp())
        for day in ('2026-10-01', '2026-10-02', '2026-10-03'):
            (dest / f'db-{day}.sqlite3.gz').write_bytes(b'old')
        path = backup_database(dest, keep=2)
        self.assertTrue(path.name.startswith('db-') and path.name.endswith('.sqlite3.gz'))
        self.assertEqual(sorted(p.name for p in dest.glob('db-*.gz')), sorted([path.name, 'db-2026-10-03.sqlite3.gz']))
        restored = dest / 'restored.sqlite3'
        restored.write_bytes(gzip.decompress(path.read_bytes()))
        db = sqlite3.connect(restored)
        users = db.execute('select username from auth_user order by username').fetchall()
        db.close()
        self.assertIn(('owner',), users)                     # the data really is in the copy

    def test_daily_maintenance_runs_every_step(self):
        import io
        import tempfile
        from datetime import timedelta
        from unittest import mock
        from django.core.management import call_command
        from django.utils import timezone
        from apps.library.models import IdempotentRequest
        old = IdempotentRequest.objects.create(key='old-key-1234567890', user=self.crew, method='POST', path='/api/x/', status_code=200)
        IdempotentRequest.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=5))
        IdempotentRequest.objects.create(key='new-key-1234567890', user=self.crew, method='POST', path='/api/x/', status_code=200)
        out = io.StringIO()
        with mock.patch.dict('os.environ', {'BACKUP_DIR': tempfile.mkdtemp()}):
            call_command('daily_maintenance', stdout=out)
        text = out.getvalue()
        for step in ('Backup:', 'Unpaid orders:', 'Retry keys: 1 removed'):
            self.assertIn(step, text)
        self.assertEqual(IdempotentRequest.objects.count(), 1)


class OverviewMonitoringTests(APITestCase):
    """Business overview additions: collected vs earned, owed now, demand, and delayed projects."""

    def setUp(self):
        from apps.library.models import Order, ProjectPayment, ProjectTracker, ServiceBooking, StaffProfile
        from django.utils import timezone
        self.today = timezone.localdate()
        now = timezone.now()
        self.owner = User.objects.create_superuser(username='mon-owner', password='pw')
        self.customer = User.objects.create_user(username='mon-cust', password='pw')
        self.client.force_authenticate(self.owner)
        o = dict(user=self.customer, customer_name='C', customer_email='c@example.com')
        # Shop: one paid online today, one cash on delivery today, one refunded today (paid 40 days ago)
        Order.objects.create(total_price=1000, payment_method='online', payment_status='Paid', status='Delivered',
                             paid_at=now, **o)
        Order.objects.create(total_price=300, payment_method='cod', payment_status='Paid', status='Delivered',
                             delivered_at=now, **o)
        Order.objects.create(total_price=200, payment_method='online', payment_status='Refunded', status='Cancelled',
                             paid_at=now - timedelta(days=40), refunded_at=now, **o)
        # Landscape: finished 50,000 job, 20,000 paid today → 30,000 owed; an open job owing 9,000
        done = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Finished',
                                             scheduled_date=self.today - timedelta(days=3), finished_at=now)
        t = ProjectTracker.objects.create(booking=done, total_price=50000, remaining_balance=30000)
        ProjectPayment.objects.create(project=t, amount=20000, method='cash', paid_at=now)
        open_ = ServiceBooking.objects.create(user=self.customer, service_type='hardscaping', status='Preparing',
                                              scheduled_date=self.today - timedelta(days=8))
        ProjectTracker.objects.create(booking=open_, total_price=9000, remaining_balance=9000,
                                      estimated_end_date=self.today - timedelta(days=2))   # overdue
        gone = ServiceBooking.objects.create(user=self.customer, service_type='maintenance', status='Cancelled',
                                             scheduled_date=self.today)
        ProjectTracker.objects.create(booking=gone, total_price=7000, remaining_balance=7000)   # not owed
        ServiceBooking.objects.create(user=self.customer, service_type='consultation', status='Pending',
                                      scheduled_date=self.today + timedelta(days=5))
        StaffProfile.objects.create(user=User.objects.create_user(username='mon-office', password='pw', is_staff=True),
                                    role='OFFICE_ADMIN')

    def analytics(self, rng='30d'):
        res = self.client.get('/api/analytics/income/', {'range': rng})
        self.assertEqual(res.status_code, 200, res.content)
        return res.data

    def test_collected_matches_the_money_report_to_the_peso(self):
        d = self.analytics()
        start = self.today - timedelta(days=29)
        money = self.client.get('/api/reports/money/', {'from': start.isoformat(), 'to': self.today.isoformat()}).data
        self.assertEqual(d['collected']['total'], money['net'])
        self.assertEqual(d['collected']['landscape']['amount'], 20000.0)
        self.assertEqual(d['collected']['ecommerce']['amount'], 1100.0)          # 1000 + 300 − 200 refund
        self.assertEqual(sum(t['landscape_collected'] + t['ecommerce_collected'] for t in d['trend']), 21100.0)
        self.assertEqual(d['landscape']['earned'], 50000.0)                      # earned ≠ collected

    def test_owed_splits_finished_from_open_and_skips_cancelled(self):
        self.assertEqual(self.analytics()['owed'],
                         {'finished': 30000.0, 'finished_count': 1, 'open': 9000.0, 'open_count': 1})

    def test_demand_counts_and_request_outcomes(self):
        from apps.library.models import ServiceBooking
        from django.utils import timezone
        future = ServiceBooking.objects.create(user=self.customer, service_type='maintenance', status='Pending',
                                               scheduled_date=self.today + timedelta(days=60))
        ServiceBooking.objects.filter(pk=future.pk).update(created_at=timezone.now() + timedelta(days=20))  # bad data
        old = ServiceBooking.objects.create(user=self.customer, service_type='maintenance', status='Finished',
                                            scheduled_date=self.today - timedelta(days=70))
        ServiceBooking.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=45))
        d = self.analytics()['demand']
        # 4 requests made in the last 30 days (finished, preparing, cancelled, pending); the future-dated
        # one and the 45-day-old one are out
        self.assertEqual((d['requests'], d['confirmed'], d['waiting'], d['cancelled']), (4, 2, 1, 1))
        self.assertEqual((d['confirmed_pct'], d['cancelled_pct']), (50.0, 25.0))
        self.assertEqual(d['orders'], 2)                                          # the refunded order is cancelled
        self.assertEqual(d['requests_change_pct'], 300.0)                        # 1 in the previous 30 days
        self.assertEqual(sum(t['requests'] for t in self.analytics()['trend']), 4)

    def test_overview_lists_late_projects_with_the_projects_page_link(self):
        from apps.library.project_board import totals
        attention = {a['key']: a for a in self.client.get('/api/admin/overview/').data['attention']}
        late = attention['delayed_projects']
        self.assertEqual(late['count'], totals(self.today)['delayed'])
        self.assertEqual(late['count'], 1)            # the overdue job; the pending one isn't due yet
        self.assertEqual(late['link'], '/manage-projects?delayed=1')
        self.assertIn('overdue', late['hint'])
        self.assertEqual(attention['unpaid']['link'], '/manage-projects?scope=finished&owing=1')

    def test_office_sees_the_late_projects_item_too(self):
        self.client.force_authenticate(User.objects.get(username='mon-office'))
        keys = [a['key'] for a in self.client.get('/api/admin/overview/').data['attention']]
        self.assertIn('delayed_projects', keys)


class SeedDemoBusinessTests(APITestCase):
    """manage.py seed_demo_business: consistent, complete demo history that --clear removes entirely."""

    @classmethod
    def setUpTestData(cls):
        from io import StringIO
        from django.core.management import call_command
        from apps.library.models import InventoryItem, StaffProfile
        cls.owner = User.objects.create_superuser(username='seed-owner', password='pw', email='owner@example.com')
        office = User.objects.create_user(username='seed-office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=office, role='OFFICE_ADMIN')
        cls.office = office
        cls.real_customer = User.objects.create_user(username='seed-real', password='pw', email='real@example.com')
        for name, cat, price in (('Fern', 'plant', 120), ('Bench', 'furniture', 4500), ('Pebbles', 'hardscape', 300)):
            InventoryItem.objects.create(name=name, category=cat, unit_price=price, stock_quantity=50)
        call_command('seed_demo_business', '--months', '3', stdout=StringIO())

    def demo(self, model, path):
        return model.objects.filter(**{f'{path}__email__iendswith': '@demo.gardenstudio.test'})

    def test_nothing_is_dated_in_the_future(self):
        from django.utils import timezone
        from apps.library.models import (Attendance, FunnelEvent, Order, ProjectHistoryLog, ProjectMilestone,
                                         ProjectPayment, ServiceBooking)
        now = timezone.now()
        checks = [
            (ServiceBooking.objects.all(), 'created_at'), (ServiceBooking.objects.all(), 'finished_at'),
            (Order.objects.all(), 'created_at'), (Order.objects.all(), 'paid_at'),
            (Order.objects.all(), 'delivered_at'), (Order.objects.all(), 'refunded_at'),
            (ProjectPayment.objects.all(), 'paid_at'), (ProjectHistoryLog.objects.all(), 'timestamp'),
            (ProjectMilestone.objects.all(), 'updated_at'), (Attendance.objects.all(), 'clock_in_time'),
            (Attendance.objects.all(), 'clock_out_time'), (FunnelEvent.objects.all(), 'created_at'),
        ]
        for qs, field in checks:
            self.assertFalse(qs.filter(**{f'{field}__gt': now}).exists(), f'{qs.model.__name__}.{field} in the future')

    def test_dates_and_people_are_consistent(self):
        from apps.library.models import Order, ServiceBooking
        bookings = ServiceBooking.objects.all()
        self.assertTrue(bookings.exists())
        self.assertFalse(bookings.filter(status='Finished', finished_at__isnull=True).exists())
        self.assertFalse(bookings.exclude(status='Finished').filter(finished_at__isnull=False).exists())
        for b in bookings.filter(status='Finished'):
            self.assertGreaterEqual(b.finished_at, b.created_at)
        orders = Order.objects.all()
        self.assertFalse(orders.filter(payment_method='online', payment_status__in=('Paid', 'Refunded'),
                                       paid_at__isnull=True).exists())
        self.assertFalse(orders.filter(status='Delivered', delivered_at__isnull=True).exists())
        self.assertFalse(orders.filter(status='Delivered', delivered_by__isnull=True).exists())
        self.assertFalse(orders.filter(payment_status='Refunded', refunded_at__isnull=True).exists())
        # Customers live in the service area, with a pin
        self.assertFalse(bookings.exclude(service_address__contains='Quezon').exists())
        self.assertFalse(bookings.filter(site_lat__isnull=True).exists())
        # Confirmed jobs mostly have a crew; finished work was clocked
        under_way = bookings.filter(status__in=('Installing', 'For Review', 'Finished'))
        self.assertFalse(under_way.filter(assigned_crew__isnull=True).exists())

    def test_project_payments_add_up_to_what_was_paid(self):
        from django.db.models import Sum
        from apps.library.models import ProjectTracker
        trackers = ProjectTracker.objects.annotate(paid_rows=Sum('payments__amount'))
        self.assertTrue(trackers.exists())
        for t in trackers:
            self.assertEqual(t.paid_rows or 0, t.total_price - t.remaining_balance, f'tracker {t.id}')

    def test_no_forgotten_shifts_and_stages_follow_status(self):
        from apps.library import field_work
        from apps.library.models import ProjectMilestone
        self.assertEqual(field_work.forgotten_shifts().count(), 0)
        # Nobody is on two jobs at once, and no shift is longer than a working day
        from apps.library.models import Attendance
        shifts = {}
        for a in Attendance.objects.order_by('staff_id', 'clock_in_time'):
            end = a.clock_out_time or a.clock_in_time
            self.assertLessEqual((end - a.clock_in_time).total_seconds(), 11 * 3600)
            previous = shifts.get(a.staff_id)
            if previous:
                self.assertGreaterEqual(a.clock_in_time, previous, f'overlapping shifts for crew {a.staff_id}')
            shifts[a.staff_id] = end
        self.assertFalse(ProjectMilestone.objects.filter(booking__status__in=('Pending', 'Cancelled')).exists())
        for_review = ProjectMilestone.objects.filter(booking__status='For Review', phase__in=field_work.CREW_STAGES)
        self.assertEqual(for_review.count(), 3 * for_review.values('booking').distinct().count())
        # The office stage agrees with the booking: awaiting sign-off = final inspection, finished = completed
        from apps.library.models import ProjectTracker
        self.assertFalse(ProjectTracker.objects.filter(booking__status='For Review').exclude(status='FINAL_INSPECTION').exists())
        self.assertFalse(ProjectTracker.objects.filter(booking__status='Finished').exclude(status='COMPLETED').exists())

    def test_collected_shows_up_and_matches_reports(self):
        from django.utils import timezone
        self.client.force_authenticate(self.owner)
        data = self.client.get('/api/analytics/income/', {'range': '30d'}).data
        self.assertGreater(data['collected']['total'], 0)
        self.assertGreater(data['collected']['landscape']['amount'], 0)
        today = timezone.localdate()
        money = self.client.get('/api/reports/money/', {'from': (today - timedelta(days=29)).isoformat(),
                                                        'to': today.isoformat()}).data
        self.assertEqual(data['collected']['total'], money['net'])
        self.assertEqual(data['landscape']['finish_date_estimated_count'], 0)
        self.assertGreater(self.client.get('/api/funnel-events/summary/').status_code, 0)

    def test_reset_is_reproducible_and_clear_removes_everything_demo(self):
        from io import StringIO
        from django.core.management import call_command
        from apps.library.models import (CashHandover, FunnelEvent, Order, ProjectPayment, ServiceBooking)
        before = (ServiceBooking.objects.count(), Order.objects.count(), ProjectPayment.objects.count())
        call_command('seed_demo_business', '--months', '3', '--reset', stdout=StringIO())
        self.assertEqual((ServiceBooking.objects.count(), Order.objects.count(), ProjectPayment.objects.count()), before)
        call_command('seed_demo_business', '--clear', stdout=StringIO())
        self.assertFalse(User.objects.filter(email__iendswith='@demo.gardenstudio.test').exists())
        self.assertEqual((ServiceBooking.objects.count(), Order.objects.count(), CashHandover.objects.count(),
                          FunnelEvent.objects.count()), (0, 0, 0, 0))
        # Real accounts are untouched
        self.assertTrue(User.objects.filter(pk__in=[self.owner.pk, self.office.pk, self.real_customer.pk]).count() == 3)


class ProductionOriginSettingsTests(APITestCase):
    """A trailing slash pasted into Render's FRONTEND_URL must not stop the server (corsheaders.E014)."""

    def test_clean_origin(self):
        from config.settings.base import clean_origin
        self.assertEqual(clean_origin(' https://site.vercel.app/ '), 'https://site.vercel.app')
        self.assertEqual(clean_origin('https://site.vercel.app//'), 'https://site.vercel.app')
        self.assertEqual(clean_origin('http://localhost:5173'), 'http://localhost:5173')

    def test_production_settings_accept_a_trailing_slash(self):
        import os, subprocess, sys, tempfile
        from pathlib import Path
        base = Path(__file__).resolve().parents[3]
        env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'config.settings.prod',
               'DJANGO_SECRET_KEY': 'x' * 60, 'ALLOWED_HOSTS': 'api.example.com',
               'FRONTEND_URL': 'https://site.vercel.app/',
               'CORS_ALLOWED_ORIGINS': 'https://site.vercel.app/, https://www.site.app/',
               'DATABASE_PATH': str(Path(tempfile.gettempdir()) / 'origin-check.sqlite3')}
        # Empty, not removed: removed ones would be read again from .env (which may point at Supabase)
        for k in ('DATABASE_URL', 'R2_MEDIA_BUCKET', 'REQUIRE_CLOUD_STORAGE', 'CORS_ALLOWED_ORIGIN_REGEXES'):
            env[k] = ''
        code = ('import django; django.setup(); from django.conf import settings as s; '
                'from django.core.management import call_command; call_command("check"); '
                'print(s.FRONTEND_URL, s.CORS_ALLOWED_ORIGINS)')
        r = subprocess.run([sys.executable, '-c', code], cwd=base, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertIn("https://site.vercel.app ['https://site.vercel.app', 'https://www.site.app']", r.stdout)


class PreviewOriginSettingsTests(APITestCase):
    """CORS_ALLOWED_ORIGIN_REGEXES: Vercel previews may call the API; loose patterns stop the server."""

    def _prod(self, regexes):
        import os, subprocess, sys, tempfile
        from pathlib import Path
        base = Path(__file__).resolve().parents[3]
        env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'config.settings.prod', 'DJANGO_SECRET_KEY': 'x' * 60,
               'ALLOWED_HOSTS': 'api.example.com', 'FRONTEND_URL': 'https://site.vercel.app',
               'CORS_ALLOWED_ORIGIN_REGEXES': regexes, 'CORS_ALLOWED_ORIGINS': '',
               'DATABASE_URL': '', 'R2_MEDIA_BUCKET': '', 'REQUIRE_CLOUD_STORAGE': '',
               'DATABASE_PATH': str(Path(tempfile.gettempdir()) / 'origin-check.sqlite3')}
        code = ('import django; django.setup(); from django.conf import settings as s; import re; '
                'from corsheaders.middleware import CorsMiddleware; m = CorsMiddleware(lambda r: None); '
                'print([o for o in ("https://site-abc123-team.vercel.app", "https://evil-site.vercel.app", '
                '"https://site.vercel.app") if m.origin_found_in_white_lists(o, __import__("urllib.parse").parse.urlsplit(o))])')
        return subprocess.run([sys.executable, '-c', code], cwd=base, env=env, capture_output=True, text=True, timeout=120)

    def test_previews_of_this_project_only(self):
        r = self._prod(r'^https://site-[a-z0-9-]+-team\.vercel\.app$')
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertIn("['https://site-abc123-team.vercel.app', 'https://site.vercel.app']", r.stdout)

    def test_loose_patterns_stop_the_server(self):
        for bad in (r'vercel\.app', r'^https://.*\.vercel\.app$', r'^https://site-[a-z0-9-]+\.vercel\.app'):
            r = self._prod(bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertIn('CORS_ALLOWED_ORIGIN_REGEXES', r.stderr)
