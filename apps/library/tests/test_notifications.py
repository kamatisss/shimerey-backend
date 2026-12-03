"""Notifications: the bell, email, push and after-commit delivery."""
import json
from unittest.mock import patch, MagicMock
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
from django.test import override_settings
from apps.library.models import InventoryItem
from .helpers import QUEZON_ADDRESS, TEST_VAPID, finish_crew_work


@override_settings(NOTIFY_EMAIL_ASYNC=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class NotificationTests(APITestCase):
    """Who hears about what (notifications.py), crew emails, links, grouping and the bell API."""

    def setUp(self):
        from apps.library.models import InventoryItem, ServiceBooking, StaffProfile
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True, email='office@example.com')
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True, first_name='Jun', email='jun@example.com')
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.crew2 = User.objects.create_user(username='crew2', password='pw', is_staff=True, first_name='Ben', email='ben@example.com')
        StaffProfile.objects.create(user=self.crew2, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='maria', password='pw', first_name='Maria', last_name='Cruz')
        self.plant = InventoryItem.objects.create(name='Fern', category='plant', unit_price=500, stock_quantity=20)
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='Softscape',
                                                     scheduled_date='2026-11-20', service_address='Lucena City')

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _notes(self, user, kind=None):
        from apps.library.models import Notification
        qs = Notification.objects.filter(user=user)
        return list(qs.filter(kind=kind) if kind else qs)

    def _cod_order(self):
        self._as(self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post('/api/checkout/', {
                'customer_name': 'Maria Cruz', 'customer_email': 'm@example.com', 'address': QUEZON_ADDRESS,
                'customer_phone': '09171234567', 'payment_method': 'cod', 'items': [{'id': self.plant.id, 'quantity': 1}]},
                format='json')
        self.assertEqual(r.status_code, 201, r.data)
        return r.data['order_id']

    def test_new_cod_orders_reach_the_office_grouped(self):
        first = self._cod_order()
        [n] = self._notes(self.office, 'order_new')
        self.assertIn(f'#{first}', n.message)
        self.assertEqual(n.link, f'/staff-dashboard?tab=orders&queue=all&q={first}&open={first}')
        second = self._cod_order()
        [n] = self._notes(self.office, 'order_new')        # still one line
        self.assertEqual(n.count, 2)
        self.assertIn('2 new orders', n.message)
        self.assertIn(f'#{second}', n.message)
        # The buyer gets their own confirmation: in the bell and by email to the checkout address
        self.assertEqual(len(self._notes(self.customer, 'order_placed')), 2)

    def test_online_order_reaches_the_office_only_once_paid(self):
        from apps.library import paymongo
        from apps.library.models import Order
        order = Order.objects.create(user=self.customer, customer_name='Maria', customer_email='m@example.com',
                                     total_price=650, payment_method='online')
        self.assertEqual(self._notes(self.office), [])
        paymongo.mark_order_paid(order, {'id': 'pay_1', 'attributes': {'amount': 65000}})
        paymongo.mark_order_paid(order, {'id': 'pay_1', 'attributes': {'amount': 65000}})   # webhook + sync
        [n] = self._notes(self.office, 'order_new')
        self.assertEqual(n.count, 1)

    def test_new_booking_reaches_the_office(self):
        self._as(self.customer)
        r = self.client.post('/api/bookings/', {'service_type': 'maintenance', 'scheduled_date': '2030-12-01',
                                                'address': QUEZON_ADDRESS}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        [n] = self._notes(self.office, 'booking_new')
        self.assertIn('Maria Cruz', n.message)
        self.assertTrue(n.link.endswith(f"&open={r.data['id']}"))

    def test_crew_assignment_notifies_and_emails_crew_and_tells_the_customer(self):
        from django.core import mail
        self._as(self.office)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f'/api/bookings/{self.booking.id}/assign_crew/', {'crew_ids': [self.crew.id]}, format='json')
        [n] = self._notes(self.crew, 'job_assigned')
        self.assertEqual(n.link, f'/staff-dashboard?tab=projects&job={self.booking.id}')
        self.assertIn('Lucena City', n.message)
        self.assertEqual([m.to for m in mail.outbox], [['jun@example.com']])
        self.assertIn(f'/staff-dashboard?tab=projects&job={self.booking.id}', mail.outbox[0].body)
        [c] = self._notes(self.customer, 'crew_assigned')
        self.assertIn('Jun', c.message)
        # Swap Jun for Ben: Ben is assigned, Jun is told he can stay home
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f'/api/bookings/{self.booking.id}/assign_crew/', {'crew_ids': [self.crew2.id]}, format='json')
        self.assertEqual(len(self._notes(self.crew2, 'job_assigned')), 1)
        self.assertEqual(len(self._notes(self.crew, 'job_unassigned')), 1)
        self.assertEqual(len(self._notes(self.crew, 'job_assigned')), 1)   # not re-sent

    def test_sign_off_round_trip(self):
        from django.core import mail
        self.booking.status = 'Installing'
        self.booking.save()
        self.booking.assigned_crew.add(self.crew)
        finish_crew_work(self.booking)
        self._as(self.crew)
        self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'For Review'}, format='json')
        self.assertEqual(len(self._notes(self.office, 'job_review')), 1)
        self._as(self.office)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(f'/api/bookings/{self.booking.id}/update_status/',
                              {'status': 'Installing', 'note': 'Mulch the front bed'}, format='json')
        [n] = self._notes(self.crew, 'job_sent_back')
        self.assertIn('Mulch the front bed', n.message)
        self.assertEqual(len(mail.outbox), 1)

    def test_customer_cancel_keeps_the_booking_and_tells_office_and_crew(self):
        from apps.library.models import ServiceBooking
        self.booking.assigned_crew.add(self.crew)
        self._as(self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.delete(f'/api/bookings/{self.booking.id}/')
        self.assertEqual(r.status_code, 204)
        self.assertEqual(ServiceBooking.objects.get(pk=self.booking.id).status, 'Cancelled')   # kept, not deleted
        self.assertEqual(len(self._notes(self.office, 'booking_cancelled')), 1)
        self.assertEqual(len(self._notes(self.crew, 'job_cancelled')), 1)
        self.assertEqual(self.client.delete(f'/api/bookings/{self.booking.id}/').status_code, 400)

    def test_customer_cannot_change_status_but_reschedule_reaches_the_crew(self):
        from apps.library.models import ServiceBooking
        self.booking.assigned_crew.add(self.crew)
        self._as(self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.patch(f'/api/bookings/{self.booking.id}/',
                                  {'status': 'Finished', 'scheduled_date': '2030-11-27'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        b = ServiceBooking.objects.get(pk=self.booking.id)
        self.assertEqual((b.status, str(b.scheduled_date)), ('Pending', '2030-11-27'))
        [n] = self._notes(self.crew, 'job_rescheduled')
        self.assertIn('Nov 20', n.message)
        self.assertIn('Nov 27', n.message)

    def test_customer_hears_about_delivery_and_drivers_about_reassignment(self):
        from apps.library.models import Order
        order = Order.objects.create(user=self.customer, customer_name='Maria', customer_email='m@example.com',
                                     total_price=650, payment_method='cod', status='Shipped')
        self._as(self.office)
        self.client.post(f'/api/orders/{order.id}/assign_delivery/', {'crew_id': self.crew.id}, format='json')
        self.client.post(f'/api/orders/{order.id}/assign_delivery/', {'crew_id': self.crew2.id}, format='json')
        self.assertEqual(len(self._notes(self.crew, 'delivery_assigned')), 1)
        self.assertEqual(len(self._notes(self.crew, 'delivery_unassigned')), 1)
        self.client.patch(f'/api/orders/{order.id}/update_status/', {'status': 'Out for Delivery'}, format='json')
        [n] = self._notes(self.customer, 'order_on_the_way')
        self.assertIn('650.00 cash', n.message)
        self.assertEqual(n.link, '/my-orders')

    # ── The customer side: every step of an order or booking reaches the buyer ──

    def test_cod_order_confirms_to_the_buyer_by_bell_and_email(self):
        from django.core import mail
        from apps.library.models import Order
        order_id = self._cod_order()
        [n] = self._notes(self.customer, 'order_placed')
        self.assertIn(f'#{order_id}', n.message)
        self.assertIn('cash on delivery', n.message)
        self.assertEqual(n.link, '/my-orders')
        [email] = [m for m in mail.outbox if m.to == ['m@example.com']]   # the address typed at checkout
        self.assertIn(f'Order received (order #{order_id})', email.subject)
        token = Order.objects.get(pk=order_id).receipt_token
        self.assertIn(f'/order-success?order_id={order_id}&token={token}', email.body)

    def test_paid_online_order_confirms_to_a_guest_by_email(self):
        from django.core import mail
        from apps.library import paymongo
        from apps.library.models import Order
        order = Order.objects.create(customer_name='Guest', customer_email='guest@example.com', total_price=650,
                                     payment_method='online', receipt_token='tok123')
        with self.captureOnCommitCallbacks(execute=True):
            paymongo.mark_order_paid(order, {'id': 'pay_1', 'attributes': {'amount': 65000}})
            paymongo.mark_order_paid(order, {'id': 'pay_1', 'attributes': {'amount': 65000}})   # webhook + sync
        guest_mail = [m for m in mail.outbox if m.to == ['guest@example.com']]
        self.assertEqual(len(guest_mail), 1)
        self.assertIn('Payment received', guest_mail[0].subject)
        self.assertIn(f'order_id={order.id}&token=tok123', guest_mail[0].body)

    def test_online_order_paid_after_expiry_warns_the_office(self):
        from apps.library import paymongo
        from apps.library.models import Order
        order = Order.objects.create(user=self.customer, customer_name='Maria', customer_email='m@example.com',
                                     total_price=650, payment_method='online', status='Cancelled', payment_status='Expired')
        paymongo.mark_order_paid(order, {'id': 'pay_1', 'attributes': {'amount': 65000}})
        [n] = self._notes(self.office, 'order_late_payment')
        self.assertIn('Check the stock', n.message)
        self.assertEqual(len(self._notes(self.customer, 'order_paid')), 1)

    def test_expired_online_order_tells_the_buyer(self):
        import datetime
        from django.utils import timezone
        from apps.library import paymongo
        from apps.library.models import Order
        order = Order.objects.create(user=self.customer, customer_name='Maria', customer_email='m@example.com',
                                     total_price=650, payment_method='online')
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - datetime.timedelta(days=1))
        self.assertEqual(paymongo.expire_unpaid_online_orders(), 1)
        [n] = self._notes(self.customer, 'order_expired')
        self.assertIn('not charged', n.message)

    def test_every_order_step_reaches_the_buyer_and_refund_is_confirmed(self):
        from django.core import mail
        from apps.library.models import Order
        order = Order.objects.create(user=self.customer, customer_name='Maria', customer_email='m@example.com',
                                     total_price=650, payment_method='online', status='Paid', payment_status='Paid')
        self._as(self.office)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(f'/api/orders/{order.id}/update_status/', {'status': 'Shipped'}, format='json')
        self.assertEqual(len(self._notes(self.customer, 'order_packed')), 1)
        self.assertEqual(mail.outbox, [])                                  # packed: the bell only
        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(f'/api/orders/{order.id}/update_status/', {'status': 'Cancelled'}, format='json')
            self.client.patch(f'/api/orders/{order.id}/update_status/', {'payment_status': 'Refunded'}, format='json')
        [c] = self._notes(self.customer, 'order_cancelled')
        self.assertIn('will be refunded', c.message)
        [r] = self._notes(self.customer, 'order_refunded')
        self.assertIn('650.00', r.message)
        self.assertEqual([m.subject.split(':', 1)[1].strip() for m in mail.outbox],
                         [f'Order cancelled (order #{order.id})', f'Refund sent (order #{order.id})'])

    def test_customer_cancelling_a_cod_order_keeps_it_and_tells_the_office(self):
        from apps.library.models import ActivityLog, Order
        order_id = self._cod_order()
        self._as(self.customer)
        self.assertEqual(self.client.delete(f'/api/orders/{order_id}/').status_code, 204)
        self.assertEqual(Order.objects.get(pk=order_id).status, 'Cancelled')
        [n] = self._notes(self.office, 'order_withdrawn')
        self.assertIn(f'#{order_id}', n.message)
        self.assertIn("Don't pack it", n.message)
        self.assertTrue(n.link.endswith(f'&open={order_id}'))              # the order still exists to open
        log = ActivityLog.objects.get(action='order_cancelled')
        self.assertEqual((log.actor, log.details['by_customer']), (self.customer, True))

    def test_new_order_is_emailed_to_the_office_with_what_packing_needs(self):
        from django.core import mail
        order_id = self._cod_order()
        [email] = [m for m in mail.outbox if m.to == ['office@example.com']]
        self.assertIn(f'New order #{order_id}', email.subject)
        self.assertIn('cash on delivery', email.subject)
        self.assertIn('1 × Fern', email.body)
        self.assertIn('Phone: 09171234567', email.body)
        self.assertIn(f'/staff-dashboard?tab=orders&queue=all&q={order_id}&open={order_id}', email.body)
        self.assertFalse([m for m in mail.outbox if m.to == ['jun@example.com']])   # crew are not emailed

    def test_online_order_paid_after_the_customer_cancelled_warns_the_office(self):
        from apps.library import paymongo
        from apps.library.models import Order
        order = Order.objects.create(user=self.customer, customer_name='Maria', customer_email='m@example.com',
                                     total_price=650, payment_method='online')
        self._as(self.customer)
        self.assertEqual(self.client.delete(f'/api/orders/{order.id}/').status_code, 204)
        self.assertEqual(self._notes(self.office, 'order_withdrawn'), [])   # unpaid online: the office never had it
        paymongo.mark_order_paid(order, {'id': 'pay_1', 'attributes': {'amount': 65000}})
        self.assertEqual(len(self._notes(self.office, 'order_late_payment')), 1)

    def test_booking_request_is_acknowledged_to_the_customer(self):
        self._as(self.customer)
        r = self.client.post('/api/bookings/', {'service_type': 'maintenance', 'scheduled_date': '2030-12-01',
                                                'address': QUEZON_ADDRESS}, format='json')
        [n] = self._notes(self.customer, 'booking_received')
        self.assertIn(f"#{r.data['id']}", n.message)

    def test_customer_reschedule_and_address_change_reach_the_office_not_the_customer(self):
        self._as(self.customer)
        self.client.patch(f'/api/bookings/{self.booking.id}/', {'scheduled_date': '2030-11-27'}, format='json')
        [n] = self._notes(self.office, 'booking_changed')
        self.assertIn('Nov 27', n.message)
        self.assertEqual(self._notes(self.customer, 'booking_rescheduled'), [])   # they made the change
        self.client.patch(f'/api/bookings/{self.booking.id}/', {'address': QUEZON_ADDRESS}, format='json')
        self.assertEqual(len(self._notes(self.office, 'booking_changed')), 2)

    def test_sign_off_tells_the_customer_the_project_is_complete(self):
        self.booking.status = 'For Review'
        self.booking.save()
        self._as(self.office)
        self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'Finished'}, format='json')
        [n] = self._notes(self.customer, 'booking_finished')
        self.assertIn('is complete', n.message)

    def test_project_payments_give_the_customer_a_receipt(self):
        from apps.library import paymongo
        from apps.library.models import ProjectPaymentRequest, ProjectTracker
        tracker = ProjectTracker.objects.create(booking=self.booking, total_price=50000, remaining_balance=50000)
        self._as(self.office)
        r = self.client.post(f'/api/projects/{tracker.id}/record-payment/', {'amount': '10000', 'method': 'cash'},
                             format='json')
        self.assertEqual(r.status_code, 200, r.data)
        [n] = self._notes(self.customer, 'payment_receipt')
        self.assertIn('₱10,000.00', n.message)
        self.assertIn('Remaining balance: ₱40,000.00', n.message)
        req = ProjectPaymentRequest.objects.create(project=tracker, label='Downpayment', amount=40000, token='t1')
        paymongo.mark_project_request_paid(req, {'id': 'pay_2', 'attributes': {'amount': 4000000}})
        latest = self._notes(self.customer, 'payment_receipt')[0]
        self.assertIn('fully paid', latest.message)
        req2 = ProjectPaymentRequest.objects.create(project=tracker, label='Extra', amount=100, token='t2')
        self.client.post(f'/api/projects/{tracker.id}/payment-requests/{req2.id}/cancel/')
        self.assertEqual(len(self._notes(self.customer, 'payment_request_withdrawn')), 1)

    def test_bell_api_is_paged_private_and_counts_unread(self):
        from apps.library.models import Notification
        for i in range(25):
            Notification.objects.create(user=self.customer, message=f'n{i}')
        Notification.objects.create(user=self.office, message='not yours')
        self._as(self.customer)
        page1 = self.client.get('/api/notifications/').data
        self.assertEqual((len(page1['results']), page1['has_more'], page1['unread']), (20, True, 25))
        self.assertEqual(page1['results'][0]['message'], 'n24')                     # newest first
        page2 = self.client.get('/api/notifications/?page=2').data
        self.assertEqual((len(page2['results']), page2['has_more']), (5, False))
        first = page1['results'][0]['id']
        self.client.patch(f'/api/notifications/{first}/mark_read/')
        self.assertEqual(self.client.get('/api/notifications/unread_count/').data['unread'], 24)
        not_mine = Notification.objects.get(user=self.office).id
        self.assertEqual(self.client.patch(f'/api/notifications/{not_mine}/mark_read/').status_code, 404)
        self.client.post('/api/notifications/mark_all_read/')
        self.assertEqual(self.client.get('/api/notifications/unread_count/').data['unread'], 0)


class AfterCommitTests(APITestCase):
    """Emails and pushes must actually run on PythonAnywhere, whose uWSGI workers never run app threads."""

    def setUp(self):
        from apps.library import after_commit
        after_commit._THREADS = None
        self.addCleanup(setattr, after_commit, '_THREADS', None)

    def _fake_uwsgi(self, **opt):
        import sys, types
        mod = types.ModuleType('uwsgi')
        mod.opt = opt
        return patch.dict(sys.modules, {'uwsgi': mod})

    def test_threads_are_detected_per_server(self):
        from apps.library.after_commit import threads_run_here
        self.assertTrue(threads_run_here())                                   # no uWSGI: gunicorn / runserver
        with self._fake_uwsgi(socket=b'/tmp/x'):
            self.assertFalse(threads_run_here())                              # PythonAnywhere
        with self._fake_uwsgi(**{'enable-threads': True}):
            self.assertTrue(threads_run_here())
        with self._fake_uwsgi(**{'threads': b'4'}):
            self.assertTrue(threads_run_here())

    @override_settings(NOTIFY_EMAIL_ASYNC=True)
    def test_without_threads_the_work_runs_right_after_the_commit(self):
        from apps.library.after_commit import run_after_commit
        ran = []
        with self._fake_uwsgi(socket=b'/tmp/x'), patch('threading.Thread') as thread:
            with self.captureOnCommitCallbacks(execute=True):
                run_after_commit(lambda: ran.append('sent'))
        self.assertEqual(ran, ['sent'])
        thread.assert_not_called()

    @override_settings(NOTIFY_EMAIL_ASYNC=True)
    def test_with_threads_the_work_goes_to_a_background_thread(self):
        from apps.library.after_commit import run_after_commit
        with patch('threading.Thread') as thread:
            with self.captureOnCommitCallbacks(execute=True):
                run_after_commit(lambda: None)
        thread.assert_called_once()
        thread.return_value.start.assert_called_once()

    @override_settings(NOTIFY_EMAIL_ASYNC=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_one_email_per_recipient_and_a_bad_address_does_not_stop_the_rest(self):
        from django.core import mail
        from apps.library import notifications
        real_send = mail.EmailMessage.send

        def send(msg, *a, **k):
            if msg.to == ['bad@example.com']:
                raise OSError('rejected')
            return real_send(msg, *a, **k)
        with patch('django.core.mail.EmailMessage.send', send), self.captureOnCommitCallbacks(execute=True):
            notifications._email_addresses(['a@example.com', 'bad@example.com', 'b@example.com', 'a@example.com'],
                                           'Hello', 'Body', '/x')
        self.assertEqual([m.to for m in mail.outbox], [['a@example.com'], ['b@example.com']])


@override_settings(NOTIFY_EMAIL_ASYNC=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', **TEST_VAPID)
class PushTests(APITestCase):
    """Web Push: subscriptions, crew-only alerts, dead-subscription cleanup, test alert, off switch."""

    def setUp(self):
        from apps.library.models import ServiceBooking, StaffProfile
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True, first_name='Jun')
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='maria', password='pw')
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='Softscape',
                                                     scheduled_date='2026-11-20', service_address='Lucena City')

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _subscribe(self, user, endpoint='https://push.example.com/abc'):
        self._as(user)
        return self.client.post('/api/push/subscribe/', {'endpoint': endpoint, 'keys': {'p256dh': 'BKey', 'auth': 'authsecret'}}, format='json')

    def test_subscribe_validates_and_one_device_has_one_owner(self):
        from apps.library.models import PushSubscription
        self._as(self.crew)
        self.assertTrue(self.client.get('/api/push/config/').data['enabled'])
        bad = self.client.post('/api/push/subscribe/', {'endpoint': 'http://insecure', 'keys': {'p256dh': 'x', 'auth': 'y'}}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self._subscribe(self.crew).data['devices'], 1)
        self._subscribe(self.crew)                                    # same phone again: still one row
        self.assertEqual(PushSubscription.objects.count(), 1)
        self._subscribe(self.office)                                  # someone else signs in on that phone
        self.assertEqual(PushSubscription.objects.get().user, self.office)

    def test_crew_assignment_pushes_to_the_crew_phone(self):
        self._subscribe(self.crew)
        self._subscribe(self.customer, 'https://push.example.com/customer')
        self._as(self.office)
        with patch('pywebpush.webpush') as wp, self.captureOnCommitCallbacks(execute=True):
            self.client.post(f'/api/bookings/{self.booking.id}/assign_crew/', {'crew_ids': [self.crew.id]}, format='json')
        self.assertEqual(wp.call_count, 1)                            # the customer's "crew assigned" is not pushed
        kwargs = wp.call_args.kwargs
        self.assertEqual(kwargs['subscription_info']['endpoint'], 'https://push.example.com/abc')
        payload = json.loads(kwargs['data'])
        self.assertIn(f'booking #{self.booking.id}', payload['title'])
        self.assertIn('Lucena City', payload['body'])
        self.assertEqual(payload['url'], f'/staff-dashboard?tab=projects&job={self.booking.id}')
        self.assertEqual(kwargs['vapid_private_key'], 'private-key-for-tests')

    def test_gone_subscriptions_are_removed(self):
        from pywebpush import WebPushException
        from apps.library.models import PushSubscription
        self._subscribe(self.crew)
        gone = WebPushException('Gone', response=MagicMock(status_code=410))
        self._as(self.crew)
        with patch('pywebpush.webpush', side_effect=gone):
            r = self.client.post('/api/push/test/')
        self.assertEqual((r.data['sent'], r.data['failed']), (0, 1))
        self.assertFalse(PushSubscription.objects.exists())

    def test_test_alert_and_unsubscribe(self):
        from apps.library.models import PushSubscription
        self._subscribe(self.crew)
        self._as(self.crew)
        with patch('pywebpush.webpush') as wp:
            r = self.client.post('/api/push/test/')
        self.assertEqual((r.data['sent'], wp.call_count), (1, 1))
        self._as(self.office)                                         # can't remove someone else's phone
        self.client.post('/api/push/unsubscribe/', {'endpoint': 'https://push.example.com/abc'}, format='json')
        self.assertTrue(PushSubscription.objects.exists())
        self._as(self.crew)
        self.client.post('/api/push/unsubscribe/', {'endpoint': 'https://push.example.com/abc'}, format='json')
        self.assertFalse(PushSubscription.objects.exists())

    @override_settings(VAPID_PRIVATE_KEY='')
    def test_without_keys_push_is_simply_off(self):
        self._as(self.crew)
        self.assertEqual(self.client.get('/api/push/config/').data, {'enabled': False, 'public_key': ''})
        self.assertEqual(self._subscribe(self.crew).status_code, 503)
        self._as(self.office)
        with patch('pywebpush.webpush') as wp, self.captureOnCommitCallbacks(execute=True):
            self.client.post(f'/api/bookings/{self.booking.id}/assign_crew/', {'crew_ids': [self.crew.id]}, format='json')
        wp.assert_not_called()
