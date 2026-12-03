"""Shop orders: stock held and packed, saved carts."""
from datetime import timedelta
from rest_framework import status
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
from apps.library.models import InventoryItem
from .helpers import QUEZON_ADDRESS


class SavedCartTests(APITestCase):
    """The shop cart follows a customer between devices; prices and stock stay the catalog's."""

    def setUp(self):
        from apps.library.models import InventoryItem
        self.user = User.objects.create_user(username='cartuser', password='pw')
        self.other = User.objects.create_user(username='cartother', password='pw')
        self.fern = InventoryItem.objects.create(name='Fern', category='plant', unit_price=500, stock_quantity=10)
        self.bench = InventoryItem.objects.create(name='Bench', category='furniture', unit_price=3000, stock_quantity=2)
        self._as(self.user)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _put(self, items):
        return self.client.put('/api/cart/', {'items': items}, format='json')

    def test_needs_sign_in(self):
        self.client.credentials()
        self.assertEqual(self.client.get('/api/cart/').status_code, 401)

    def test_empty_cart_before_anything_is_saved(self):
        r = self.client.get('/api/cart/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['items'], [])

    def test_save_and_read_back_with_live_product_data(self):
        r = self._put([{'id': self.fern.id, 'quantity': 2}, {'id': self.bench.id, 'quantity': 1}])
        self.assertEqual(r.status_code, 200, r.data)
        self.fern.unit_price = 450
        self.fern.save()
        r = self.client.get('/api/cart/')
        lines = {l['product']['name']: l for l in r.data['items']}
        self.assertEqual(lines['Fern']['quantity'], 2)
        self.assertEqual(float(lines['Fern']['product']['unit_price']), 450.0)   # the catalog's price, not a copy

    def test_lines_are_merged_capped_and_unknown_ids_dropped(self):
        r = self._put([{'id': self.fern.id, 'quantity': 600}, {'id': self.fern.id, 'quantity': 600},
                       {'id': 999999, 'quantity': 1}, {'id': self.bench.id, 'quantity': 0}])
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([(l['product']['id'], l['quantity']) for l in r.data['items']], [(self.fern.id, 999)])

    def test_malformed_requests_are_refused(self):
        self.assertEqual(self._put('nope').status_code, 400)
        self.assertEqual(self._put([{'id': 'x', 'quantity': 1}]).status_code, 400)
        self.assertEqual(self._put([{'id': self.fern.id, 'quantity': 1}] * 61).status_code, 400)

    def test_archived_items_are_left_out(self):
        self._put([{'id': self.fern.id, 'quantity': 1}, {'id': self.bench.id, 'quantity': 1}])
        self.bench.is_active = False
        self.bench.save()
        names = [l['product']['name'] for l in self.client.get('/api/cart/').data['items']]
        self.assertEqual(names, ['Fern'])

    def test_each_customer_sees_only_their_own_cart(self):
        self._put([{'id': self.fern.id, 'quantity': 3}])
        self._as(self.other)
        self.assertEqual(self.client.get('/api/cart/').data['items'], [])

    def test_placing_an_order_empties_the_saved_cart(self):
        self._put([{'id': self.fern.id, 'quantity': 2}])
        r = self.client.post('/api/checkout/', {
            'customer_name': 'Buyer', 'customer_email': 'b@example.com', 'address': QUEZON_ADDRESS,
            'customer_phone': '09171234567', 'payment_method': 'cod',
            'items': [{'id': self.fern.id, 'quantity': 2}]}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.client.get('/api/cart/').data['items'], [])


class OrderStockFlowTests(APITestCase):
    """Panel revision 6: an order holds its items at checkout (no longer for sale, still on the shelf), packing takes
    them off the shelf at once, and a cancel or expiry gives back exactly what the order holds (inventory.py)."""

    def setUp(self):
        from apps.library.models import InventoryItem, StaffProfile
        self.office = User.objects.create_user('office', 'office@example.com', 'pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.customer = User.objects.create_user('cust', 'cust@example.com', 'pw')
        self.item = InventoryItem.objects.create(name='Areca Palm', category='plant', unit_price=500,
                                                 stock_quantity=10, reorder_level=2)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _order(self, qty=3, method='cod'):
        self._as(self.customer)
        r = self.client.post('/api/checkout/', {
            'customer_name': 'Cust', 'customer_email': 'c@example.com', 'address': QUEZON_ADDRESS,
            'customer_phone': '09171234567', 'payment_method': method,
            'items': [{'id': self.item.id, 'quantity': qty}]}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        return r.data['order_id']

    def _status(self, order_id, status):
        self._as(self.office)
        r = self.client.patch(f'/api/orders/{order_id}/update_status/', {'status': status}, format='json')
        self.assertEqual(r.status_code, 200, r.data)

    def _stock(self):
        self.item.refresh_from_db()
        return self.item.stock_quantity, self.item.reserved_quantity, self.item.on_shelf

    def _moves(self, reason):
        from apps.library.models import StockMovement
        return list(StockMovement.objects.filter(item=self.item, reason=reason))

    def test_checkout_holds_and_packing_takes_it_off_the_shelf(self):
        from apps.library.models import Order
        oid = self._order(3)
        self.assertEqual(self._stock(), (7, 3, 10))        # 7 for sale, 3 held, 10 still on the shelf
        [sale] = self._moves('sale')
        self.assertEqual((sale.change, sale.shelf_change, sale.quantity_after, sale.reserved_after, sale.order_id),
                         (-3, 0, 7, 3, oid))
        self.assertEqual(Order.objects.get(pk=oid).stock_state, 'reserved')
        self._as(self.office)   # the inventory screen sees the three numbers
        row = self.client.get(f'/api/inventory/{self.item.id}/').data
        self.assertEqual((row['stock_quantity'], row['reserved_quantity'], row['on_shelf']), (7, 3, 10))

        self._status(oid, 'Shipped')                        # packed
        self.assertEqual(self._stock(), (7, 0, 7))          # off the shelf at once; what's for sale is unchanged
        [packed] = self._moves('packed')
        self.assertEqual((packed.change, packed.shelf_change, packed.order_id), (0, -3, oid))
        self._status(oid, 'Out for Delivery')
        self._status(oid, 'Delivered')
        self.assertEqual(self._stock(), (7, 0, 7))          # delivery moves no stock
        self.assertEqual(len(self._moves('packed')), 1)
        self.assertEqual(Order.objects.get(pk=oid).stock_state, 'packed')

    def test_cancel_before_packing_puts_it_back_on_sale(self):
        oid = self._order(3)
        self._status(oid, 'Cancelled')
        self.assertEqual(self._stock(), (10, 0, 10))
        [back] = self._moves('released')
        self.assertEqual((back.change, back.shelf_change, back.order_id), (3, 0, oid))
        self.assertIn('cancelled', back.note)               # the history says what happened, not the old status

    def test_cancel_after_packing_returns_the_goods_to_the_shelf(self):
        oid = self._order(3)
        self._status(oid, 'Shipped')
        self._status(oid, 'Cancelled')
        self.assertEqual(self._stock(), (10, 0, 10))
        [back] = self._moves('returned')
        self.assertEqual((back.change, back.shelf_change), (3, 3))
        self.assertIn('after packing', back.note)
        self.assertEqual(self._moves('released'), [])

    def test_customer_cancel_and_office_delete_give_back_once(self):
        from apps.library.models import Order
        oid = self._order(2)
        self._as(self.customer)
        self.assertEqual(self.client.delete(f'/api/orders/{oid}/').status_code, 204)
        self.assertEqual(self._stock(), (10, 0, 10))
        self.assertIn('by the customer', self._moves('released')[0].note)
        self._as(self.office)   # deleting the cancelled order gives nothing back a second time
        self.client.delete(f'/api/orders/{oid}/')
        self.assertEqual(self._stock(), (10, 0, 10))
        self.assertFalse(Order.objects.filter(pk=oid).exists())

    def test_expiry_gives_back_and_a_late_payment_holds_again(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library import paymongo
        from apps.library.models import Order, Notification
        oid = self._order(4, method='online')
        Order.objects.filter(pk=oid).update(created_at=timezone.now() - timedelta(days=1))
        self.assertEqual(paymongo.expire_unpaid_online_orders(), 1)
        self.assertEqual(self._stock(), (10, 0, 10))
        self.assertIn('expired', self._moves('released')[0].note)
        order = Order.objects.get(pk=oid)
        paymongo.mark_order_paid(order, {'id': 'pay_1', 'attributes': {'amount': int(order.total_price * 100)}})
        self.assertEqual(self._stock(), (6, 4, 10))         # held again: it can be packed
        self.assertEqual(Order.objects.get(pk=oid).stock_state, 'reserved')
        note = Notification.objects.get(user=self.office, kind='order_late_payment')
        self.assertIn('held for it again', note.message)

    def test_a_late_payment_with_too_little_stock_takes_nothing_and_says_so(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library import paymongo
        from apps.library.models import Order, Notification
        oid = self._order(4, method='online')
        Order.objects.filter(pk=oid).update(created_at=timezone.now() - timedelta(days=1))
        paymongo.expire_unpaid_online_orders()
        self._order(8)                                       # someone else bought most of them meanwhile
        order = Order.objects.get(pk=oid)
        paymongo.mark_order_paid(order, {'id': 'pay_1', 'attributes': {'amount': int(order.total_price * 100)}})
        self.assertEqual(self._stock(), (2, 8, 10))          # nothing taken for the late order
        self.assertIn('Not enough stock now for: Areca Palm',
                      Notification.objects.get(user=self.office, kind='order_late_payment').message)
        self._status(oid, 'Shipped')                         # packing it anyway takes what is for sale
        self.assertEqual(self._stock(), (0, 8, 8))

    def test_a_stock_count_is_the_shelf(self):
        self._order(3)                                       # 7 for sale, 3 held, 10 on the shelf
        self._as(self.office)
        url = f'/api/inventory/{self.item.id}/adjust_stock/'
        r = self.client.post(url, {'reason': 'count', 'quantity': 9}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self._stock(), (6, 3, 9))           # one missing from the shelf: one fewer for sale
        r = self.client.post(url, {'reason': 'count', 'quantity': 2}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('held for orders', str(r.data))
        r = self.client.post(url, {'reason': 'damaged', 'quantity': 7}, format='json')   # only 6 are free
        self.assertEqual(r.status_code, 400)
        self.assertIn('held for orders', str(r.data))

    def test_orders_that_never_held_stock_give_nothing_back(self):
        """Demo data and orders made in the Django admin never took stock: cancelling them must not add any."""
        from apps.library.models import Order, OrderItem
        order = Order.objects.create(customer_name='Demo', customer_email='d@demo.gardenstudio.test',
                                     customer_address='x', total_price=1000, payment_method='cod')
        OrderItem.objects.create(order=order, item=self.item, quantity=2, price_at_booking=500)
        self._status(order.id, 'Cancelled')
        self.assertEqual(self._stock(), (10, 0, 10))
        order2 = Order.objects.create(customer_name='Demo', customer_email='d@demo.gardenstudio.test',
                                      customer_address='x', total_price=1000, payment_method='cod')
        OrderItem.objects.create(order=order2, item=self.item, quantity=2, price_at_booking=500)
        self._status(order2.id, 'Shipped')                   # packing still takes it off the shelf
        self.assertEqual(self._stock(), (8, 0, 8))
