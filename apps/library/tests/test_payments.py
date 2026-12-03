"""Payments: checkout security, PayMongo, payment requests, downpayments and cash hand-over."""
import json
from datetime import timedelta
from unittest.mock import patch
from rest_framework import status
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
from django.test import override_settings
from apps.library.models import InventoryItem
from .helpers import MoneyControlBase, QUEZON_ADDRESS


class CheckoutSecurityTests(APITestCase):
    """The server prices every order; nothing the browser sends can change what is charged."""

    def setUp(self):
        from apps.library.models import InventoryItem
        self.user = User.objects.create_user(username='buyer', password='pw')
        self.other = User.objects.create_user(username='other', password='pw')
        self.plant = InventoryItem.objects.create(name='Fern', category='plant', unit_price=500, stock_quantity=10)
        self._as(self.user)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _order(self, items, **extra):
        return self.client.post('/api/checkout/', {
            'customer_name': 'Buyer', 'customer_email': 'b@example.com', 'address': QUEZON_ADDRESS,
            'customer_phone': '09171234567',
            'payment_method': 'cod', 'items': items, **extra}, format='json')

    def test_client_total_is_ignored(self):
        from apps.library.models import Order
        r = self._order([{'id': self.plant.id, 'quantity': 2}], total_price=1)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['total_price'], 1150.0)  # 2 × ₱500 + ₱150 delivery
        self.assertEqual(Order.objects.get(pk=r.data['order_id']).total_price, 1150)

    def test_bad_quantities_and_empty_carts_are_rejected(self):
        for items in ([], [{'id': self.plant.id, 'quantity': -10}], [{'id': self.plant.id, 'quantity': 0}],
                      [{'id': self.plant.id, 'quantity': 'lots'}], [{'quantity': 1}]):
            self.assertEqual(self._order(items).status_code, 400, items)
        self.plant.refresh_from_db()
        self.assertEqual(self.plant.stock_quantity, 10)  # a negative quantity can't add stock

    def test_duplicate_lines_are_merged_against_stock(self):
        r = self._order([{'id': self.plant.id, 'quantity': 6}, {'id': self.plant.id, 'quantity': 6}])
        self.assertEqual(r.status_code, 400)
        self.assertIn('Insufficient stock', r.data['error'])

    def test_delivery_fee_comes_from_the_rate_card(self):
        from apps.library.models import PricingSettings
        ps = PricingSettings.current()
        ps.shipping_fee = 250
        ps.save()
        self.assertEqual(self._order([{'id': self.plant.id, 'quantity': 1}]).data['total_price'], 750.0)

    def test_phone_must_be_a_ph_mobile_and_is_normalised(self):
        from apps.library.models import Order
        for bad in ('', '09856857', '0917123456789', '0217123456', 'call me'):
            r = self._order([{'id': self.plant.id, 'quantity': 1}], customer_phone=bad)
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn('mobile number', r.data['error'])
        for good in ('0917 123 4567', '+63 917-123-4567', '639171234567', '9171234567'):
            r = self._order([{'id': self.plant.id, 'quantity': 1}], customer_phone=good)
            self.assertEqual(r.status_code, 201, good)
            self.assertEqual(Order.objects.get(pk=r.data['order_id']).customer_phone, '09171234567')

    def test_cod_has_a_cap_from_the_rate_card(self):
        from apps.library.models import PricingSettings
        ps = PricingSettings.current()
        ps.cod_max_amount = 1000
        ps.save()
        r = self._order([{'id': self.plant.id, 'quantity': 2}])  # ₱1,150 > ₱1,000
        self.assertEqual(r.status_code, 400)
        self.assertIn('up to ₱1,000', r.data['error'])
        self.plant.refresh_from_db()
        self.assertEqual(self.plant.stock_quantity, 10)  # rolled back
        self.assertEqual(self._order([{'id': self.plant.id, 'quantity': 2}], payment_method='online').status_code, 201)
        ps.cod_max_amount = 0  # 0 = no limit
        ps.save()
        self.assertEqual(self._order([{'id': self.plant.id, 'quantity': 2}]).status_code, 201)

    def test_guests_cannot_use_cod(self):
        self.client.credentials()
        r = self._order([{'id': self.plant.id, 'quantity': 1}])
        self.assertEqual(r.status_code, 400)
        self.assertIn('log in', r.data['error'])
        self.assertEqual(self._order([{'id': self.plant.id, 'quantity': 1}], payment_method='online').status_code, 201)

    def test_only_the_owner_can_pay_and_never_twice(self):
        from apps.library.models import Order
        order_id = self._order([{'id': self.plant.id, 'quantity': 1}]).data['order_id']
        self._as(self.other)
        self.assertEqual(self.client.post('/api/create-checkout-session/', {'order_id': order_id}, format='json').status_code, 404)
        Order.objects.filter(pk=order_id).update(payment_status='Paid')
        self._as(self.user)
        r = self.client.post('/api/create-checkout-session/', {'order_id': order_id}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('already Paid', r.data['error'])


@override_settings(PAYMONGO_SECRET_KEY='sk_test_x', PAYMONGO_WEBHOOK_SECRET='whsk_test',
                   PAYMONGO_ORDER_TTL_MINUTES=60, FRONTEND_URL='http://front')
class PayMongoTests(APITestCase):
    """GCash/Maya/card checkout through PayMongo; all HTTP calls are mocked."""

    def test_a_public_key_is_refused_before_calling_paymongo(self):
        """pk_… in PAYMONGO_SECRET_KEY: PayMongo answers "Public keys are not allowed" only when a checkout is made;
        refuse it up front with a plain message and never send it."""
        from apps.library import paymongo
        with override_settings(PAYMONGO_SECRET_KEY='pk_test_x'), patch('apps.library.paymongo.requests.request') as call,                 self.assertLogs('apps.library.paymongo', 'ERROR'):
            with self.assertRaisesMessage(paymongo.PayMongoError, 'the payment key is wrong'):
                paymongo.retrieve_checkout_session('cs_1')
            call.assert_not_called()

    def setUp(self):
        from apps.library.models import InventoryItem
        self.user = User.objects.create_user(username='buyer', password='pw')
        self.plant = InventoryItem.objects.create(name='Fern', category='plant', unit_price=500, stock_quantity=10)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.user).access_token}')

    def _order(self, method='online', qty=2):
        r = self.client.post('/api/checkout/', {
            'customer_name': 'Buyer', 'customer_email': 'b@example.com', 'address': QUEZON_ADDRESS,
            'customer_phone': '09171234567',
            'payment_method': method, 'items': [{'id': self.plant.id, 'quantity': qty}]}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        return r.data

    @staticmethod
    def _session(status='active', paid_amount=None):
        payments = [{'id': 'pay_1', 'attributes': {'status': 'paid', 'amount': paid_amount}}] if paid_amount else []
        return {'id': 'cs_1', 'attributes': {'status': status, 'checkout_url': 'https://pm.test/cs_1',
                                             'payments': payments, 'metadata': {}}}

    def _webhook(self, body, secret='whsk_test'):
        import hashlib, hmac
        raw = json.dumps(body).encode()
        sig = hmac.new(secret.encode(), b'123.' + raw, hashlib.sha256).hexdigest()
        return self.client.generic('POST', '/api/paymongo-webhook/', raw, content_type='application/json',
                                   HTTP_PAYMONGO_SIGNATURE=f't=123,te={sig},li=')

    def test_checkout_session_is_itemised_and_reused(self):
        from apps.library.models import Order
        data = self._order()
        with patch('apps.library.paymongo._request', return_value=self._session()) as req:
            r = self.client.post('/api/create-checkout-session/', {'order_id': data['order_id']}, format='json')
        self.assertEqual(r.data['checkout_url'], 'https://pm.test/cs_1')
        attrs = req.call_args.args[2]['data']['attributes']
        self.assertEqual(sum(li['amount'] * li['quantity'] for li in attrs['line_items']), 115000)  # ₱1,150.00
        self.assertIn('gcash', attrs['payment_method_types'])
        self.assertIn('qrph', attrs['payment_method_types'])
        self.assertIn(f"token={data['receipt_token']}", attrs['success_url'])
        self.assertEqual(Order.objects.get(pk=data['order_id']).paymongo_checkout_id, 'cs_1')
        # "Pay now" again: the open session is reused, no new one is created
        with patch('apps.library.paymongo._request', return_value=self._session()) as req:
            self.client.post('/api/create-checkout-session/', {'order_id': data['order_id']}, format='json')
        self.assertEqual([c.args[0] for c in req.call_args_list], ['GET', 'GET'])

    def test_signed_webhook_marks_order_paid(self):
        from apps.library.models import Order
        data = self._order()
        Order.objects.filter(pk=data['order_id']).update(paymongo_checkout_id='cs_1')
        event = {'data': {'attributes': {'type': 'checkout_session.payment.paid',
                                         'data': self._session(paid_amount=115000)}}}
        self.assertEqual(self._webhook(event, secret='wrong').status_code, 400)
        self.assertEqual(Order.objects.get(pk=data['order_id']).payment_status, 'Pending')
        self.assertEqual(self._webhook(event).status_code, 200)
        order = Order.objects.get(pk=data['order_id'])
        self.assertEqual((order.payment_status, order.status, order.paymongo_payment_id), ('Paid', 'Paid', 'pay_1'))

    def test_short_payment_is_not_accepted(self):
        from apps.library.models import Order
        data = self._order()
        Order.objects.filter(pk=data['order_id']).update(paymongo_checkout_id='cs_1')
        event = {'data': {'attributes': {'type': 'checkout_session.payment.paid',
                                         'data': self._session(paid_amount=100)}}}
        self._webhook(event)
        self.assertEqual(Order.objects.get(pk=data['order_id']).payment_status, 'Pending')

    def test_receipt_needs_token_or_owner_and_syncs_payment(self):
        from apps.library.models import Order
        data = self._order()
        Order.objects.filter(pk=data['order_id']).update(paymongo_checkout_id='cs_1')
        url = f"/api/order-receipt/{data['order_id']}/"
        self.client.credentials()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(url, {'token': 'guess'}).status_code, 404)
        with patch('apps.library.paymongo._request', return_value=self._session(paid_amount=115000)):
            r = self.client.get(url, {'token': data['receipt_token']})
        self.assertEqual(r.data['payment_status'], 'Paid')  # no webhook needed on localhost

    def test_abandoned_online_order_expires_and_returns_stock(self):
        from apps.library.models import Order
        from django.utils import timezone
        data = self._order(qty=3)
        cod = self._order(method='cod', qty=1)
        Order.objects.update(created_at=timezone.now() - timedelta(hours=2))
        self.plant.refresh_from_db()
        self.assertEqual(self.plant.stock_quantity, 6)
        self.client.get('/api/orders/')
        order = Order.objects.get(pk=data['order_id'])
        self.assertEqual((order.status, order.payment_status), ('Cancelled', 'Expired'))
        self.assertEqual(Order.objects.get(pk=cod['order_id']).status, 'Pending')  # COD is never expired
        self.plant.refresh_from_db()
        self.assertEqual(self.plant.stock_quantity, 9)

    def test_customer_cancel_returns_stock_but_paid_orders_stay(self):
        from apps.library.models import Order
        first, second = self._order(qty=2), self._order(qty=2)
        self.assertEqual(self.client.delete(f"/api/orders/{first['order_id']}/").status_code, 204)
        self.plant.refresh_from_db()
        self.assertEqual(self.plant.stock_quantity, 8)
        # Kept as Cancelled, not deleted: it stays in the history and the reports
        self.assertEqual(Order.objects.get(pk=first['order_id']).status, 'Cancelled')
        self.assertEqual(self.client.delete(f"/api/orders/{first['order_id']}/").status_code, 400)   # once only
        self.plant.refresh_from_db()
        self.assertEqual(self.plant.stock_quantity, 8)                     # stock not returned twice
        Order.objects.filter(pk=second['order_id']).update(payment_status='Paid')
        self.assertEqual(self.client.delete(f"/api/orders/{second['order_id']}/").status_code, 400)


@override_settings(PAYMONGO_SECRET_KEY='sk_test_x', PAYMONGO_WEBHOOK_SECRET='whsk_test', FRONTEND_URL='http://front')
class ProjectPaymentRequestTests(APITestCase):
    """Staff send the downpayment or balance link (amounts computed, billing.py); the customer pays through
    the /pay/<token> link (PayMongo mocked)."""

    def setUp(self):
        from apps.library.models import StaffProfile, ServiceBooking, ProjectTracker
        self.admin = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.admin, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw', first_name='Ana',
                                                 email='ana@example.com')
        booking = ServiceBooking.objects.create(user=self.customer, service_type='Softscape',
                                                scheduled_date='2026-11-01')
        self.tracker = ProjectTracker.objects.create(booking=booking, total_price=40000, remaining_balance=40000)
        self.url = f'/api/projects/{self.tracker.id}/payment-requests/'

    def _as(self, user):
        if user is None:
            self.client.credentials()
        else:
            self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _request(self, kind='downpayment'):
        """The downpayment is 50% of the ₱40,000 contract price (the rate card's default): ₱20,000."""
        self._as(self.admin)
        r = self.client.post(self.url, {'kind': kind}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        return r.data

    @staticmethod
    def _session(paid_amount=None):
        payments = [{'id': 'pay_9', 'attributes': {'status': 'paid', 'amount': paid_amount}}] if paid_amount else []
        return {'id': 'cs_9', 'attributes': {'status': 'active', 'checkout_url': 'https://pm.test/cs_9',
                                             'payments': payments, 'metadata': {}}}

    def test_only_office_admins_create_requests_within_the_balance(self):
        from apps.library.models import Notification
        self._as(self.crew)
        # Crew who aren't on this job can't even see the project (404); crew on it are refused (403)
        self.assertIn(self.client.post(self.url, {'kind': 'downpayment'}, format='json').status_code, (403, 404))
        self._as(self.customer)
        self.assertEqual(self.client.post(self.url, {'kind': 'downpayment'}, format='json').status_code, 403)
        data = self._request()
        self.assertEqual((data['kind'], data['amount'], data['label']), ('downpayment', 20000.0, 'Downpayment (50%)'))
        self.assertTrue(data['pay_url'].startswith('http://front/pay/'))
        self.assertTrue(Notification.objects.filter(user=self.customer, kind='payment_request',
                                                    link='/pay/' + data['pay_url'].rsplit('/', 1)[1]).exists())
        self._as(self.admin)
        r = self.client.post(self.url, {'kind': 'downpayment'}, format='json')   # one open downpayment link at a time
        self.assertEqual(r.status_code, 400)
        self.assertIn('already open', r.data['error'])
        # The open ₱20,000 downpayment counts against the ₱40,000 balance: the balance link asks for the rest
        self.assertEqual(self._request('balance')['amount'], 20000.0)
        self._as(self.admin)
        r = self.client.post(self.url, {'kind': 'balance'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('Nothing left', r.data['error'])
        self._as(self.customer)  # the customer can see their own requests
        self.assertEqual(len(self.client.get(self.url).data), 2)

    def test_pay_link_checkout_and_sync_lowers_the_balance_once(self):
        token = self._request()['pay_url'].rsplit('/', 1)[1]
        self._as(None)  # the link works without logging in
        self.assertEqual(self.client.get('/api/project-payments/wrong-token/').status_code, 404)
        detail = self.client.get(f'/api/project-payments/{token}/').data
        self.assertEqual((detail['amount'], detail['status'], detail['customer_first_name']), (20000.0, 'PENDING', 'Ana'))
        self.assertNotIn('ana@example.com', str(detail))

        with patch('apps.library.paymongo._request', return_value=self._session()) as req:
            r = self.client.post(f'/api/project-payments/{token}/checkout/')
        self.assertEqual(r.data['checkout_url'], 'https://pm.test/cs_9')
        attrs = req.call_args.args[2]['data']['attributes']
        self.assertEqual(attrs['line_items'][0]['amount'], 2000000)
        self.assertEqual(attrs['metadata']['project_payment_request_id'], str(self.tracker.payment_requests.get().id))

        with patch('apps.library.paymongo._request', return_value=self._session(paid_amount=2000000)):
            self.assertEqual(self.client.get(f'/api/project-payments/{token}/').data['status'], 'PAID')
            self.client.get(f'/api/project-payments/{token}/')  # second sync must not pay twice
            self.assertEqual(self.client.post(f'/api/project-payments/{token}/checkout/').status_code, 400)
        self.tracker.refresh_from_db()
        self.assertEqual(self.tracker.remaining_balance, 20000)
        self.assertEqual(self.tracker.history_logs.filter(remarks__startswith='Payment received online').count(), 1)

    def test_webhook_marks_request_paid(self):
        import hashlib, hmac
        self._request()
        req = self.tracker.payment_requests.get()
        req.paymongo_checkout_id = 'cs_9'
        req.save()
        raw = json.dumps({'data': {'attributes': {'type': 'checkout_session.payment.paid',
                                                  'data': self._session(paid_amount=2000000)}}}).encode()
        sig = hmac.new(b'whsk_test', b'1.' + raw, hashlib.sha256).hexdigest()
        r = self.client.generic('POST', '/api/paymongo-webhook/', raw, content_type='application/json',
                                HTTP_PAYMONGO_SIGNATURE=f't=1,te={sig},li=')
        self.assertEqual(r.status_code, 200)
        req.refresh_from_db()
        self.tracker.refresh_from_db()
        self.assertEqual((req.status, req.paymongo_payment_id), ('PAID', 'pay_9'))
        self.assertEqual(self.tracker.remaining_balance, 20000)

    def test_cancelled_request_cannot_be_paid_and_frees_the_balance(self):
        data = self._request('balance')   # the whole ₱40,000
        token = data['pay_url'].rsplit('/', 1)[1]
        cancel = f"{self.url}{data['id']}/cancel/"
        self._as(self.crew)
        self.assertEqual(self.client.post(cancel).status_code, 403)
        self._as(self.admin)
        self.assertEqual(self.client.post(cancel).data['status'], 'CANCELLED')
        self.assertEqual(self.client.post(cancel).status_code, 400)
        self._as(None)
        self.assertEqual(self.client.post(f'/api/project-payments/{token}/checkout/').status_code, 400)
        self.assertEqual(self._request('balance')['amount'], 40000.0)  # the full balance can be requested again

    def test_new_request_is_emailed_and_can_be_resent(self):
        from django.core import mail
        data = self._request()
        self.assertTrue(data['email_sent'])
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ['ana@example.com'])
        self.assertIn('₱20,000.00', email.subject)
        self.assertIn(data['pay_url'], email.body)
        self.assertIn(data['pay_url'], email.alternatives[0][0])  # HTML version with the Pay button

        resend = f"{self.url}{data['id']}/send-email/"
        self._as(self.crew)
        self.assertEqual(self.client.post(resend).status_code, 403)
        self._as(self.admin)
        self.assertEqual(self.client.post(resend).status_code, 200)
        self.assertEqual(len(mail.outbox), 2)

    def test_email_problems_never_block_the_request(self):
        from django.core import mail
        with patch('django.core.mail.EmailMultiAlternatives.send', side_effect=OSError('SMTP down')):
            data = self._request()
        self.assertFalse(data['email_sent'])
        self.assertIn('Copy the link', data['email_message'])
        self.customer.email = ''
        self.customer.save()
        data = self._request('balance')
        self.assertFalse(data['email_sent'])
        self.assertIn('no email', data['email_message'])
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.tracker.payment_requests.count(), 2)


class CashHandoverTests(MoneyControlBase):
    """COD cash: with the crew until the office counts it in."""

    def setUp(self):
        super().setUp()
        self.a = self._order(700, delivered_by=self.crew)
        self.b = self._order(1300, delivered_by=self.crew)
        self._order(900, method='online', delivered_by=self.crew)   # paid online: no cash
        self._order(400, delivered_by=self.office)                   # the office delivered it: no handover

    def test_cash_with_crew_and_exact_handover(self):
        from apps.library.models import ActivityLog, Notification
        self._as(self.office)
        r = self.client.get('/api/cash/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data['crew']), 1)
        row = r.data['crew'][0]
        self.assertEqual((row['crew_id'], row['total'], len(row['orders'])), (self.crew.id, '2000.00', 2))

        self._as(self.crew)
        mine = self.client.get('/api/orders/my_deliveries/').data
        self.assertEqual((mine['cash_to_hand_in'], mine['cash_orders']), ('2000.00', 2))

        self._as(self.office)
        r = self.client.post('/api/cash/receive/', {'crew': self.crew.id, 'orders': [self.a.id, self.b.id], 'counted': '2000'},
                             format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['difference'], '0.00')
        self.a.refresh_from_db()
        self.assertIsNotNone(self.a.cash_handover_id)
        self.assertEqual(self.client.get('/api/cash/').data['crew'], [])
        self.assertTrue(Notification.objects.filter(user=self.crew, kind='cash_received').exists())
        self.assertTrue(ActivityLog.objects.filter(action='cash_received', actor=self.office).exists())
        self._as(self.owner)
        keys = [a['key'] for a in self.client.get('/api/admin/overview/').data['attention']]
        self.assertNotIn('cash', keys)

    def test_short_count_needs_a_note_and_is_kept(self):
        self._as(self.office)
        body = {'crew': self.crew.id, 'orders': [self.a.id, self.b.id], 'counted': '1900'}
        r = self.client.post('/api/cash/receive/', body, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('note', r.data['error'])
        r = self.client.post('/api/cash/receive/', {**body, 'note': 'Customer paid ₱100 less, will settle'}, format='json')
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data['difference'], '-100.00')

    def test_same_cash_cannot_be_received_twice(self):
        self._as(self.office)
        body = {'crew': self.crew.id, 'orders': [self.a.id], 'counted': '700'}
        self.assertEqual(self.client.post('/api/cash/receive/', body, format='json').status_code, 201)
        self.assertEqual(self.client.post('/api/cash/receive/', body, format='json').status_code, 400)

    def test_overview_shows_cash_and_crew_cannot_record(self):
        self._as(self.owner)
        cash = {a['key']: a for a in self.client.get('/api/admin/overview/').data['attention']}['cash']
        self.assertEqual(cash['count'], 2)
        self.assertIn('2,000', cash['hint'])
        self._as(self.crew)
        self.assertEqual(self.client.get('/api/cash/').status_code, 403)
        self.assertEqual(self.client.post('/api/cash/receive/', {'crew': self.crew.id, 'orders': [self.a.id], 'counted': 700},
                                          format='json').status_code, 403)


class DownpaymentRulesTests(APITestCase):
    """Panel revision 5: the downpayment is the rate card's % of the contract price, never typed. It is asked for
    when the office confirms the booking, follows price changes while unpaid, and cash payments close the links
    they cover (PayMongo mocked)."""

    def setUp(self):
        from apps.library.models import PricingSettings, ProjectTracker, ServiceBooking, StaffProfile
        self.admin = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.admin, role='OFFICE_ADMIN')
        self.customer = User.objects.create_user(username='cust', password='pw', first_name='Ana', email='ana@example.com')
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='Softscape',
                                                     scheduled_date='2030-11-01', status='Pending')
        self.tracker = ProjectTracker.objects.create(booking=self.booking, total_price=40000, remaining_balance=40000)
        self.ps = PricingSettings.current()
        self.url = f'/api/projects/{self.tracker.id}/'
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.admin).access_token}')
        # No real PayMongo calls: an open link is "not paid yet", and expiring a checkout does nothing
        for target in ('apps.library.paymongo.sync_project_request_payment',):
            p = patch(target, side_effect=lambda req: req)
            p.start()
            self.addCleanup(p.stop)
        p = patch('apps.library.paymongo.expire_checkout_session')
        self.expired = p.start()
        self.addCleanup(p.stop)

    def _confirm(self):
        return self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'Preparing'}, format='json')

    def _dp(self):
        return self.tracker.payment_requests.get(kind='downpayment', status='PENDING')

    def test_percent_comes_from_the_rate_card(self):
        self.ps.downpayment_percent = 30
        self.ps.save()
        r = self.client.post(f'{self.url}payment-requests/', {'kind': 'downpayment'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['amount'], r.data['label']), (12000.0, 'Downpayment (30%)'))
        billing = self.client.get(self.url).data['billing']
        self.assertEqual(billing['downpayment'], {'percent': 30.0, 'amount': 12000.0, 'due': 12000.0, 'paid': False,
                                                  'open_request': r.data['id']})
        self.assertEqual(billing['balance_requestable'], 28000.0)

    def test_confirming_the_booking_sends_the_downpayment_once(self):
        from django.core import mail
        from apps.library.models import Notification
        r = self._confirm()
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['downpayment_request']['amount'], r.data['downpayment_request']['kind']), (20000.0, 'downpayment'))
        self.assertTrue(Notification.objects.filter(user=self.customer, kind='payment_request').exists())
        self.assertTrue(any('₱20,000.00' in m.subject for m in mail.outbox))
        # Back to "To confirm" and confirmed again: still one downpayment link
        self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'Pending'}, format='json')
        self.assertIsNone(self._confirm().data['downpayment_request'])
        self.assertEqual(self.tracker.payment_requests.filter(kind='downpayment').count(), 1)
        # The customer's booking card shows it
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.customer).access_token}')
        card = self.client.get(f'/api/bookings/{self.booking.id}/').data['tracker']
        self.assertEqual((card['downpayment']['amount'], card['downpayment']['paid']), (20000.0, False))

    def test_nothing_to_ask_without_a_price_or_a_percent(self):
        self.tracker.total_price = self.tracker.remaining_balance = 0
        self.tracker.save()
        self.assertIsNone(self._confirm().data['downpayment_request'])
        r = self.client.post(f'{self.url}payment-requests/', {'kind': 'downpayment'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('contract price', r.data['error'])
        self.assertFalse(self.tracker.payment_requests.exists())

    def test_typed_amounts_are_refused(self):
        r = self.client.post(f'{self.url}payment-requests/', {'amount': 5000, 'label': 'Downpayment'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(self.tracker.payment_requests.exists())

    def test_an_unpaid_link_follows_the_contract_price(self):
        from apps.library.models import Notification
        self._confirm()
        req = self._dp()
        req.paymongo_checkout_id = 'cs_old'
        req.save()
        self.client.patch(self.url, {'total_price': '50000.00', 'remaining_balance': '50000.00'}, format='json')
        req.refresh_from_db()
        self.assertEqual((req.amount, req.paymongo_checkout_id, req.status), (25000, '', 'PENDING'))
        self.expired.assert_called_with('cs_old')   # the open checkout held the old amount
        self.assertTrue(Notification.objects.filter(user=self.customer, message__contains='₱25,000.00').exists())
        self.assertTrue(self.tracker.history_logs.filter(remarks__contains='₱20,000.00 → ₱25,000.00').exists())

    def test_a_paid_downpayment_is_left_alone_and_never_asked_again(self):
        self._confirm()
        r = self.client.post(f'{self.url}record-payment/', {'kind': 'downpayment', 'method': 'cash'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['remaining_balance'], '20000.00')
        self.assertEqual(self.tracker.payment_requests.get(kind='downpayment').status, 'CANCELLED')   # paid in person
        self.assertTrue(r.data['billing']['downpayment']['paid'])
        self.client.patch(self.url, {'total_price': '60000.00', 'remaining_balance': '40000.00'}, format='json')
        self.assertFalse(self.tracker.payment_requests.filter(status='PENDING').exists())
        # The higher price raised the downpayment to ₱30,000: ₱10,000 more is due, and only that is asked for
        r = self.client.post(f'{self.url}payment-requests/', {'kind': 'downpayment'}, format='json')
        self.assertEqual(r.data['amount'], 10000.0)

    def test_cash_payments_are_picked_not_typed(self):
        r = self.client.post(f'{self.url}record-payment/', {'kind': 'other', 'amount': 5000, 'method': 'cash'}, format='json')
        self.assertEqual(r.data['remaining_balance'], '35000.00')
        # The ₱5,000 counts towards the ₱20,000 downpayment
        r = self.client.post(f'{self.url}record-payment/', {'kind': 'downpayment', 'method': 'ewallet'}, format='json')
        self.assertEqual(r.data['remaining_balance'], '20000.00')
        self.assertEqual(self.client.post(f'{self.url}record-payment/', {'kind': 'downpayment', 'method': 'cash'},
                                          format='json').status_code, 400)   # already paid
        self.client.post(f'{self.url}payment-requests/', {'kind': 'balance'}, format='json')
        r = self.client.post(f'{self.url}record-payment/', {'kind': 'balance', 'method': 'bank'}, format='json')
        self.assertEqual(r.data['remaining_balance'], '0.00')
        self.assertEqual(self.tracker.payment_requests.get(kind='balance').status, 'CANCELLED')   # nothing left to pay online
        self.assertEqual(self.client.post(f'{self.url}record-payment/', {'kind': 'nope', 'method': 'cash'},
                                          format='json').status_code, 400)

    def test_the_percent_is_set_in_pricing_from_0_to_100(self):
        r = self.client.patch('/api/pricing/', {'downpayment_percent': 101}, format='json')
        self.assertEqual(r.status_code, 400)
        r = self.client.patch('/api/pricing/', {'downpayment_percent': 30}, format='json')
        self.assertEqual((r.status_code, r.data['downpayment_percent']), (200, 30.0))
