"""Accounts: my account, privacy, closing, sign-out everywhere, owner panel, history and security."""
import os
import json
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
import io
from django.core.files.uploadedfile import SimpleUploadedFile
from apps.library.models import InventoryItem
from .helpers import MoneyControlBase


class AccountChangeSummaryTests(MoneyControlBase):
    """User accounts → the confirm dialog: what deactivating / changing a role touches, and the optional reason."""

    def test_crew_summary_counts_open_work_and_cash(self):
        import datetime
        from apps.library.models import ServiceBooking
        self._order(700, delivered_by=self.crew)                        # COD cash still with the crew
        self._order(300, method='online', delivered_by=self.crew)       # paid online: no cash
        pending = self._order(500, delivered_by=None, delivery_crew=self.crew)
        pending.status = 'Out for Delivery'
        pending.save()
        today = datetime.date.today()
        for st in ('Pending', 'Installing', 'Finished', 'Cancelled'):
            b = ServiceBooking.objects.create(user=self.customer, service_type='maintenance', scheduled_date=today, status=st)
            b.assigned_crew.add(self.crew)

        self._as(self.owner)
        r = self.client.get(f'/api/users/{self.crew.id}/summary/')
        self.assertEqual(r.status_code, 200, r.data)
        crew = r.data['crew']   # (hours, shift and phone sync are checked in OwnerAccountPanelTests)
        self.assertEqual((crew['upcoming_jobs'], crew['deliveries'], crew['cash_held']), (2, 1, {'orders': 1, 'total': 700.0}))

        r = self.client.get(f'/api/users/{self.customer.id}/summary/')
        self.assertIsNone(r.data['crew'])
        self.assertEqual(r.data['orders'], {'total': 3, 'open': 1})
        self.assertEqual(r.data['bookings'], {'total': 4, 'open': 2})

    def test_owner_only(self):
        self._as(self.office)
        self.assertEqual(self.client.get(f'/api/users/{self.crew.id}/summary/').status_code, 403)

    def test_reason_goes_into_the_activity_log(self):
        from apps.library.models import ActivityLog
        self._as(self.owner)
        r = self.client.patch(f'/api/users/{self.crew.id}/', {'is_active': False, 'reason': '  Resigned \n end of Nov '},
                              format='json')
        self.assertEqual(r.status_code, 200, r.data)
        entry = ActivityLog.objects.get(action='account_disabled')
        self.assertIn('reason: Resigned end of Nov', entry.summary)
        self.assertEqual(entry.details['reason'], 'Resigned end of Nov')
        # No reason: the entry reads as before
        self.client.patch(f'/api/users/{self.crew.id}/', {'is_active': True}, format='json')
        self.assertNotIn('reason', ActivityLog.objects.get(action='account_enabled').summary)


class OwnerAccountPanelTests(MoneyControlBase):
    """User accounts → the side panel: edit details, reset link, sign out everywhere, the fuller summary."""

    def test_owner_edits_details_by_my_account_rules(self):
        from apps.library.models import AccountProfile, ActivityLog
        User.objects.create_user(username='other', email='taken@example.com')
        self._as(self.owner)
        url = f'/api/users/{self.customer.id}/details/'
        r = self.client.patch(url, {'first_name': ' ', 'email': 'TAKEN@example.com', 'phone': '12345'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(set(r.data), {'first_name', 'email', 'phone'})

        r = self.client.patch(url, {'first_name': '  Ana  Marie ', 'last_name': 'Cruz', 'email': 'ana@example.com',
                                    'phone': '+63 917 123 4567', 'username': 'hijack'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.first_name, self.customer.email, self.customer.username), ('Ana Marie', 'ana@example.com', 'cust'))
        self.assertEqual(AccountProfile.objects.get(user=self.customer).phone, '09171234567')
        entry = ActivityLog.objects.get(action='details_changed')
        self.assertEqual(entry.actor, self.owner)
        self.assertIn('name, email (none → ana@example.com), mobile number of Ana Marie Cruz', entry.summary)

        # Sending the same values again changes nothing and logs nothing
        r = self.client.patch(url, {'first_name': 'Ana Marie', 'phone': '09171234567'}, format='json')
        self.assertEqual((r.status_code, r.data['changed']), (200, []))
        self.assertEqual(ActivityLog.objects.filter(action='details_changed').count(), 1)

    def test_only_the_owner_and_never_a_closed_account(self):
        from django.utils import timezone
        from apps.library.models import AccountProfile
        self._as(self.office)
        for path in ('details/', 'send_reset_link/', 'sign_out_everywhere/', 'summary/'):
            method = self.client.get if path == 'summary/' else self.client.post if 'details' not in path else self.client.patch
            self.assertEqual(method(f'/api/users/{self.crew.id}/{path}').status_code, 403, path)
        AccountProfile.objects.create(user=self.customer, closed_at=timezone.now())
        self._as(self.owner)
        self.assertEqual(self.client.patch(f'/api/users/{self.customer.id}/details/', {'last_name': 'X'}, format='json').status_code, 400)
        self.assertEqual(self.client.post(f'/api/users/{self.customer.id}/send_reset_link/').status_code, 400)

    def test_send_reset_link(self):
        from django.core import mail
        from apps.library.models import ActivityLog
        self._as(self.owner)
        r = self.client.post(f'/api/users/{self.crew.id}/send_reset_link/')
        self.assertEqual(r.status_code, 400)                      # no email on the account
        self.assertIn('no email', r.data['error'])
        self.crew.email = 'eddie@example.com'
        self.crew.save()
        r = self.client.post(f'/api/users/{self.crew.id}/send_reset_link/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['eddie@example.com'])
        self.assertIn('administrator sent you this link', mail.outbox[0].body)
        self.assertIn('/reset-password?uid=', mail.outbox[0].body)
        self.assertTrue(ActivityLog.objects.filter(action='reset_link_sent').exists())
        self.crew.is_active = False
        self.crew.save()
        self.assertEqual(self.client.post(f'/api/users/{self.crew.id}/send_reset_link/').status_code, 400)

    def test_sign_out_everywhere(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        from apps.library.models import ActivityLog
        crew_token = str(RefreshToken.for_user(self.crew).access_token)
        self._as(self.owner)
        self.assertEqual(self.client.post(f'/api/users/{self.owner.id}/sign_out_everywhere/').status_code, 400)
        r = self.client.post(f'/api/users/{self.crew.id}/sign_out_everywhere/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNotNone(r.data['signed_out_everywhere_at'])
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {crew_token}')
        self.assertEqual(self.client.get('/api/me/').status_code, 401)
        self.assertEqual(ActivityLog.objects.get(action='signed_out_everywhere').actor, self.owner)

    def test_summary_money_hours_and_sync(self):
        import datetime
        from django.utils import timezone
        from apps.library.models import Attendance, ProjectTracker, ServiceBooking
        self._order(700, method='online')                                   # paid order
        refunded = self._order(300, method='online')
        refunded.payment_status = 'Refunded'
        refunded.save()                                                     # refunded: not counted
        booking = ServiceBooking.objects.create(user=self.customer, service_type='maintenance',
                                                scheduled_date=datetime.date.today(), status='Installing')
        ProjectTracker.objects.create(booking=booking, total_price=10000, remaining_balance=4000)
        gone = ServiceBooking.objects.create(user=self.customer, service_type='maintenance',
                                             scheduled_date=datetime.date.today(), status='Cancelled')
        ProjectTracker.objects.create(booking=gone, total_price=5000, remaining_balance=5000)
        start = timezone.localtime().replace(day=1, hour=0, minute=1, second=0, microsecond=0)
        Attendance.objects.create(staff=self.crew, clock_in_time=start, clock_out_time=start + datetime.timedelta(hours=1, minutes=30))
        last_month = start - datetime.timedelta(days=3)
        Attendance.objects.create(staff=self.crew, clock_in_time=last_month, clock_out_time=last_month + datetime.timedelta(hours=8))

        self._as(self.owner)
        r = self.client.get(f'/api/users/{self.customer.id}/summary/')
        self.assertEqual(r.data['money'], {'paid': 6700.0, 'owed': 4000.0})
        crew = self.client.get(f'/api/users/{self.crew.id}/summary/').data['crew']
        self.assertEqual((crew['hours_this_month'], crew['on_shift'], crew['sync']['state']), (1.5, False, 'never'))

    def test_sign_in_records_last_login_and_emails_stay_unique(self):
        self.customer.email = 'cust@example.com'
        self.customer.save()
        self.assertIsNone(self.customer.last_login)
        self.assertEqual(self.client.post('/api/token/', {'username': 'cust', 'password': 'pw'}).status_code, 200)
        self.customer.refresh_from_db()
        self.assertIsNotNone(self.customer.last_login)
        self._as(self.owner)
        r = self.client.post('/api/users/', {'username': 'dup', 'email': 'CUST@example.com', 'role': 'CUSTOMER'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('email', r.data)


class AccountHistoryTests(MoneyControlBase):
    """User accounts → panel → History: done to the account, done by them, and their records, in one timeline."""

    def _history(self, user, **params):
        r = self.client.get(f'/api/users/{user.id}/history/', params)
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def test_one_timeline_from_every_source(self):
        import datetime
        from django.utils import timezone
        from apps.library.models import Attendance, InventoryItem, ServiceBooking
        from apps.library import cash
        self._as(self.owner)
        self.client.patch(f'/api/users/{self.crew.id}/', {'is_active': False, 'reason': 'On leave'}, format='json')
        self.client.patch(f'/api/users/{self.crew.id}/', {'is_active': True}, format='json')
        now = timezone.now()
        Attendance.objects.create(staff=self.crew, clock_in_time=now - datetime.timedelta(hours=8), clock_out_time=now,
                                  clock_in_address='Tiaong', clock_out_address='Tiaong')
        a = self._order(700, delivered_by=self.crew)
        cash.receive(self.crew.id, [a.id], a.total_price, '', self.office)
        ServiceBooking.objects.create(user=self.crew, service_type='maintenance', scheduled_date=datetime.date.today())
        # The crew member's own action (actor = them)
        item = InventoryItem.objects.create(name='Fern', category='plant', unit_price=50, stock_quantity=3)
        from apps.library import activity
        activity.record(self.crew, 'stock', 'price_changed', 'Changed Fern from ₱50.00 to ₱65.00', item=item.id)

        rows = self._history(self.crew)['results']
        by_type = {r['type']: r for r in rows}
        self.assertEqual(by_type['account_disabled']['group'], 'account')
        self.assertEqual((by_type['account_disabled']['by'], by_type['account_disabled']['reason']), ('owner', 'On leave'))
        self.assertEqual(by_type['account_disabled']['text'], 'Disabled the account of Eddie')   # reason not repeated
        self.assertEqual(by_type['price_changed']['group'], 'actions')
        for t in ('clock_in', 'clock_out', 'delivery', 'cash_handover', 'booking'):
            self.assertEqual(by_type[t]['group'], 'records', t)
        self.assertIn('collected ₱700.00 cash', by_type['delivery']['text'])
        self.assertEqual([r['at'] for r in rows], sorted((r['at'] for r in rows), reverse=True))

        only = self._history(self.crew, show='account')['results']
        self.assertEqual({r['group'] for r in only}, {'account'})
        self.assertEqual({r['type'] for r in only}, {'account_disabled', 'account_enabled'})
        # The owner's own history lists those as things they did, not things done to them
        self.assertIn('account_disabled', {r['type'] for r in self._history(self.owner, show='actions')['results']})

    def test_pages_never_skip_rows_with_the_same_time(self):
        from django.utils import timezone
        from apps.library.models import Order
        for i in range(35):
            self._order(100 + i)
        Order.objects.filter(user=self.customer).update(created_at=timezone.now())   # all at the same instant
        self._as(self.owner)
        first = self._history(self.customer, show='records')
        self.assertEqual(len(first['results']), 30)
        self.assertIsNotNone(first['next'])
        second = self._history(self.customer, show='records', cursor=first['next'])
        self.assertIsNone(second['next'])
        keys = [r['key'] for r in first['results'] + second['results']]
        self.assertEqual((len(keys), len(set(keys))), (35, 35))

    def test_owner_only(self):
        self._as(self.office)
        self.assertEqual(self.client.get(f'/api/users/{self.crew.id}/history/').status_code, 403)


class SecurityTests(MoneyControlBase):
    """Pre-deploy hardening: password reset by emailed link, rate limits, uploads, crew data scope."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()  # rate-limit counters
        super().setUp()
        self.customer.email = 'cust@example.com'
        self.customer.save()

    def test_old_username_email_reset_is_gone(self):
        r = self.client.post('/api/reset-password/', {'username': 'owner', 'email': 'o@example.com', 'new_password': 'hijacked-123'})
        self.assertEqual(r.status_code, 404)
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.check_password('pw'))

    def test_reset_by_emailed_link_once(self):
        import re
        from django.core import mail
        r = self.client.post('/api/password-reset/', {'email': 'CUST@example.com'})
        self.assertEqual(r.status_code, 200)
        same = self.client.post('/api/password-reset/', {'email': 'nobody@example.com'})
        self.assertEqual(same.data['message'], r.data['message'])           # no account enumeration
        self.assertEqual(len(mail.outbox), 1)
        uid, token = re.search(r'reset-password\?uid=([\w-]+)&token=([\w-]+)', mail.outbox[0].body).groups()

        weak = self.client.post('/api/password-reset/confirm/', {'uid': uid, 'token': token, 'new_password': '12345678'})
        self.assertEqual(weak.status_code, 400)
        ok = self.client.post('/api/password-reset/confirm/', {'uid': uid, 'token': token, 'new_password': 'Ferns&Pebbles-2026'})
        self.assertEqual(ok.status_code, 200, ok.data)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.check_password('Ferns&Pebbles-2026'))
        again = self.client.post('/api/password-reset/confirm/', {'uid': uid, 'token': token, 'new_password': 'Another-pass-99'})
        self.assertEqual(again.status_code, 400)                              # single use
        forged = self.client.post('/api/password-reset/confirm/', {'uid': uid, 'token': 'abc-123', 'new_password': 'Another-pass-99'})
        self.assertEqual(forged.status_code, 400)

    def test_login_is_rate_limited(self):
        codes = [self.client.post('/api/token/', {'username': 'owner', 'password': f'guess-{i}'}).status_code for i in range(12)]
        self.assertEqual(codes[0], 401)
        self.assertEqual(codes[-1], 429)

    def test_sign_up_needs_a_real_password(self):
        weak = self.client.post('/api/register/', {'username': 'newbie', 'email': 'n@example.com', 'password': '1234',
                                                   'accept_privacy': True})
        self.assertEqual(weak.status_code, 400)
        self.assertIn('password', weak.data)
        ok = self.client.post('/api/register/', {'username': 'newbie', 'email': 'n@example.com', 'password': 'Garden-Path-77',
                                                 'accept_privacy': True})
        self.assertEqual(ok.status_code, 201)
        self.assertFalse(User.objects.get(username='newbie').is_staff)

    def test_sign_up_records_privacy_consent(self):
        from apps.library.models import PrivacyConsent
        from apps.library.serializers import PRIVACY_POLICY_VERSION
        form = {'username': 'maria', 'email': 'm@example.com', 'password': 'Garden-Path-77'}
        for refused in ({}, {'accept_privacy': False}):
            r = self.client.post('/api/register/', {**form, **refused})
            self.assertEqual(r.status_code, 400)
            self.assertIn('accept_privacy', r.data)
        self.assertFalse(User.objects.filter(username='maria').exists())       # no account without consent
        self.assertEqual(self.client.post('/api/register/', {**form, 'accept_privacy': True}).status_code, 201)
        consent = PrivacyConsent.objects.get(user__username='maria')
        self.assertEqual(consent.policy_version, PRIVACY_POLICY_VERSION)

    def test_design_image_upload_only_takes_images(self):
        import io
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image
        self._as(self.customer)
        html = SimpleUploadedFile('evil.html', b'<script>alert(1)</script>', content_type='text/html')
        self.assertEqual(self.client.post('/api/upload-design-image/', {'image': html}).status_code, 400)
        buf = io.BytesIO()
        Image.new('RGB', (40, 30), 'green').save(buf, 'PNG')
        with self.settings(MEDIA_ROOT=__import__('tempfile').mkdtemp()):
            r = self.client.post('/api/upload-design-image/', {'image': SimpleUploadedFile('yard.png', buf.getvalue(), content_type='image/png')})
        self.assertEqual(r.status_code, 201)
        self.assertTrue(r.data['url'].endswith('.jpg'))

    def test_crew_only_see_their_own_jobs_projects_and_designs(self):
        from apps.library.models import GardenDesign, ProjectTracker, ServiceBooking
        mine_design = GardenDesign.objects.create(user=self.customer, name='Mine')
        other_design = GardenDesign.objects.create(user=self.customer, name='Other')
        mine = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Installing',
                                             scheduled_date='2026-10-22', design=mine_design)
        mine.assigned_crew.add(self.crew)
        other = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Installing',
                                              scheduled_date='2026-10-22', design=other_design)
        t1 = ProjectTracker.objects.create(booking=mine, total_price=1000, remaining_balance=1000)
        ProjectTracker.objects.create(booking=other, total_price=9000, remaining_balance=9000)
        self._as(self.crew)
        projects = self.client.get('/api/projects/').data
        ids = [p['id'] for p in (projects['results'] if isinstance(projects, dict) else projects)]
        self.assertEqual(ids, [t1.id])
        self.assertEqual(self.client.get(f'/api/designs/{mine_design.id}/').status_code, 200)
        self.assertEqual(self.client.get(f'/api/designs/{other_design.id}/').status_code, 404)
        self._as(self.office)
        projects = self.client.get('/api/projects/').data
        self.assertEqual(len(projects['results'] if isinstance(projects, dict) else projects), 2)

    def test_owner_can_add_a_user_without_a_password(self):
        self._as(self.owner)
        r = self.client.post('/api/users/', {'username': 'newcrew', 'email': 'c@example.com', 'role': 'FIELD_CREW'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(User.objects.get(username='newcrew').has_usable_password())

    def test_production_settings_refuse_unsafe_values(self):
        import importlib
        import os
        import sys
        from unittest import mock
        from django.core.exceptions import ImproperlyConfigured

        def load_prod(env):
            # Fresh copies of base + prod under these variables; the running settings are untouched
            with mock.patch.dict(os.environ, env):
                for name in ('config.settings.prod', 'config.settings.base'):
                    sys.modules.pop(name, None)
                try:
                    return importlib.import_module('config.settings.prod')
                finally:
                    for name in ('config.settings.prod', 'config.settings.base'):
                        sys.modules.pop(name, None)

        with self.assertRaises(ImproperlyConfigured):
            load_prod({'DJANGO_SECRET_KEY': '', 'ALLOWED_HOSTS': 'x.example.com'})
        with self.assertRaises(ImproperlyConfigured):
            load_prod({'DJANGO_SECRET_KEY': 'k' * 60, 'ALLOWED_HOSTS': ''})
        prod = load_prod({'DJANGO_SECRET_KEY': 'k' * 60, 'ALLOWED_HOSTS': 'x.example.com',
                          'FRONTEND_URL': 'https://shop.example.com', 'DJANGO_DEBUG': ''})
        self.assertFalse(prod.DEBUG)
        self.assertFalse(prod.CORS_ALLOW_ALL_ORIGINS)
        self.assertEqual(prod.CORS_ALLOWED_ORIGINS, ['https://shop.example.com'])
        self.assertEqual(prod.ALLOWED_HOSTS, ['x.example.com'])


class MyAccountTests(APITestCase):
    """account.py: people read and correct their own details; email and password need the current password."""

    def setUp(self):
        self.user = User.objects.create_user(username='maria', password='Garden-pass-2026', email='maria@example.com',
                                             first_name='Maria')
        self.other = User.objects.create_user(username='jose', password='Garden-pass-2026', email='jose@example.com')
        self._as(self.user)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def test_read_and_correct_name_and_mobile(self):
        r = self.client.get('/api/me/')
        self.assertEqual((r.data['username'], r.data['first_name'], r.data['phone'], r.data['role']), ('maria', 'Maria', '', 'customer'))
        r = self.client.patch('/api/me/', {'first_name': '  Maria  Clara ', 'last_name': 'Santos', 'phone': '+63 917-123-4567'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['first_name'], r.data['last_name'], r.data['phone']), ('Maria Clara', 'Santos', '09171234567'))
        # Fresh tokens carry the new name, so the app's header changes at once
        from rest_framework_simplejwt.tokens import AccessToken
        self.assertEqual(AccessToken(r.data['tokens']['access'])['first_name'], 'Maria Clara')
        # The username is the sign-in name: it can't be changed here
        self.client.patch('/api/me/', {'username': 'hacker'}, format='json')
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, 'maria')

    def test_bad_values_are_refused_and_the_number_can_be_cleared(self):
        self.assertEqual(self.client.patch('/api/me/', {'phone': '12345'}, format='json').status_code, 400)
        self.assertEqual(self.client.patch('/api/me/', {'first_name': '   '}, format='json').status_code, 400)
        self.client.patch('/api/me/', {'phone': '09171234567'}, format='json')
        r = self.client.patch('/api/me/', {'phone': ''}, format='json')
        self.assertEqual(r.data['phone'], '')

    def test_change_password_needs_the_current_one(self):
        url = '/api/me/password/'
        r = self.client.post(url, {'current_password': 'wrong', 'new_password': 'Another-pass-2026'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('current_password', r.data)
        self.assertEqual(self.client.post(url, {'current_password': 'Garden-pass-2026', 'new_password': '123'}, format='json').status_code, 400)
        r = self.client.post(url, {'current_password': 'Garden-pass-2026', 'new_password': 'Another-pass-2026'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn('access', r.data['tokens'])
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('Another-pass-2026'))

    def test_change_email_needs_the_password_and_must_be_free(self):
        url = '/api/me/email/'
        self.assertEqual(self.client.post(url, {'email': 'new@example.com', 'current_password': 'nope'}, format='json').status_code, 400)
        r = self.client.post(url, {'email': 'JOSE@example.com', 'current_password': 'Garden-pass-2026'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('Another account', r.data['email'])
        self.assertEqual(self.client.post(url, {'email': 'not-an-email', 'current_password': 'Garden-pass-2026'}, format='json').status_code, 400)
        r = self.client.post(url, {'email': 'maria.santos@example.com', 'current_password': 'Garden-pass-2026'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['email'], 'maria.santos@example.com')

    def test_sign_up_refuses_an_email_already_in_use(self):
        self.client.credentials()
        r = self.client.post('/api/register/', {'username': 'maria2', 'email': 'Maria@Example.com', 'password': 'Garden-pass-2026',
                                                'accept_privacy': True}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('email', r.data)

    def test_needs_sign_in(self):
        self.client.credentials()
        self.assertEqual(self.client.get('/api/me/').status_code, 401)


class AccountPrivacyTests(APITestCase):
    """account_privacy.py: consent record, a copy of your data, closing the account (anonymised, records kept)."""

    def setUp(self):
        from apps.library.models import (AccountProfile, GardenDesign, InventoryItem, Order, PrivacyConsent,
                                         SavedAddress, ServiceBooking, ServiceReview)
        self.user = User.objects.create_user(username='lina', password='Garden-pass-2026', email='lina@example.com',
                                             first_name='Lina', last_name='Cruz')
        AccountProfile.objects.create(user=self.user, phone='09171234567')
        PrivacyConsent.objects.create(user=self.user, policy_version='2026-01-01')
        SavedAddress.objects.create(user=self.user, city_code='045624000', barangay_code='045624002', street='12 Quezon Ave',
                                    lat=13.93, lng=121.61, contact_phone='09171234567')
        self.draft = GardenDesign.objects.create(user=self.user, name='Just trying')
        self.booked = GardenDesign.objects.create(user=self.user, name='The one we built')
        self.booking = ServiceBooking.objects.create(user=self.user, service_type='Softscape', scheduled_date='2026-10-01',
                                                     status='Finished', design=self.booked, contact_number='09171234567',
                                                     site_lat=13.93, site_lng=121.61)
        ServiceReview.objects.create(booking=self.booking, user=self.user, rating=5, comment='Lovely work', is_public=True)
        item = InventoryItem.objects.create(name='Fern', category='plant', unit_price=150, stock_quantity=5)
        self.order = Order.objects.create(user=self.user, customer_name='Lina Cruz', customer_email='lina@example.com',
                                          customer_phone='09171234567', customer_address='12 Quezon Ave, Lucena',
                                          total_price=300, status='Delivered', delivery_lat=13.9, delivery_lng=121.6)
        self.order.items.create(item=item, quantity=2, price_at_booking=150)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.user).access_token}')

    def test_consent_shows_and_the_updated_notice_can_be_accepted(self):
        r = self.client.get('/api/me/privacy/')
        self.assertEqual(r.data['consent']['version'], '2026-01-01')
        self.assertFalse(r.data['up_to_date'])
        self.assertTrue(r.data['can_close'])
        r = self.client.post('/api/me/privacy/accept/')
        self.assertTrue(r.data['up_to_date'])

    def test_download_my_data(self):
        import json
        r = self.client.get('/api/me/export/')
        self.assertEqual(r.status_code, 200)
        self.assertIn('attachment', r['Content-Disposition'])
        data = json.loads(r.content)
        self.assertEqual(data['account']['phone'], '09171234567')
        self.assertEqual(len(data['addresses']), 1)
        self.assertEqual(data['orders'][0]['items'][0]['quantity'], 2)
        self.assertEqual(data['service_reviews'][0]['comment'], 'Lovely work')

    def test_open_work_blocks_closing(self):
        from apps.library.models import ProjectTracker, ServiceBooking
        open_booking = ServiceBooking.objects.create(user=self.user, service_type='maintenance', scheduled_date='2027-01-05', status='Pending')
        ProjectTracker.objects.create(booking=self.booking, total_price=1000, remaining_balance=400)
        blockers = self.client.get('/api/me/privacy/').data['blockers']
        self.assertTrue(any(f'#{open_booking.id}' in b and 'Cancel it' in b for b in blockers))
        self.assertTrue(any('unpaid balance' in b for b in blockers))
        r = self.client.post('/api/me/close/', {'current_password': 'Garden-pass-2026', 'confirm': 'CLOSE'}, format='json')
        self.assertEqual(r.status_code, 409)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_close_needs_password_and_the_word(self):
        self.assertEqual(self.client.post('/api/me/close/', {'current_password': 'nope', 'confirm': 'CLOSE'}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/me/close/', {'current_password': 'Garden-pass-2026', 'confirm': 'yes'}, format='json').status_code, 400)

    def test_closing_erases_the_person_and_keeps_the_records(self):
        from apps.library.models import (ActivityLog, GardenDesign, Order, SavedAddress, ServiceBooking, ServiceReview)
        from apps.library.serializers import public_reviewer_name
        r = self.client.post('/api/me/close/', {'current_password': 'Garden-pass-2026', 'confirm': 'close'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(self.user.username.startswith(f'deleted-{self.user.id}-'))
        self.assertEqual((self.user.email, self.user.first_name, self.user.last_name), ('', '', ''))
        self.assertFalse(self.user.has_usable_password())
        self.assertEqual(self.user.account_profile.phone, '')
        self.assertFalse(SavedAddress.objects.filter(user=self.user).exists())
        self.assertFalse(GardenDesign.objects.filter(pk=self.draft.pk).exists())       # never booked: gone
        self.assertTrue(GardenDesign.objects.filter(pk=self.booked.pk).exists())       # the built design stays
        order = Order.objects.get(pk=self.order.pk)                                    # the sale stays, minus phone and pin
        self.assertEqual((order.customer_phone, order.delivery_lat, str(order.total_price)), ('', None, '300.00'))
        booking = ServiceBooking.objects.get(pk=self.booking.pk)
        self.assertEqual((booking.contact_number, booking.site_lat), ('', None))
        review = ServiceReview.objects.get(booking=self.booking)
        self.assertEqual(public_reviewer_name(review.user), 'Verified customer')
        self.assertTrue(ActivityLog.objects.filter(action='account_closed').exists())
        # The old sign-in no longer works
        self.client.credentials()
        r = self.client.post('/api/token/', {'username': 'lina', 'password': 'Garden-pass-2026'}, format='json')
        self.assertEqual(r.status_code, 401)

    def test_staff_close_through_the_owner(self):
        from apps.library.models import StaffProfile
        staff = User.objects.create_user(username='office2', password='Garden-pass-2026', is_staff=True)
        StaffProfile.objects.create(user=staff, role='OFFICE_ADMIN')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(staff).access_token}')
        self.assertFalse(self.client.get('/api/me/privacy/').data['can_close'])
        r = self.client.post('/api/me/close/', {'current_password': 'Garden-pass-2026', 'confirm': 'CLOSE'}, format='json')
        self.assertEqual(r.status_code, 409)


class ClosedAccountsTests(APITestCase):
    """User accounts → Closed: the owner sees closed accounts and what was kept; they can't be revived or deleted."""

    def setUp(self):
        from apps.library.models import Order, ServiceBooking
        self.owner = User.objects.create_superuser(username='owner1', password='Garden-pass-2026', email='o@example.com')
        self.customer = User.objects.create_user(username='rosa', password='Garden-pass-2026', email='rosa@example.com')
        self.other = User.objects.create_user(username='ben', password='Garden-pass-2026')
        Order.objects.create(user=self.customer, customer_name='Rosa', customer_email='rosa@example.com', customer_address='Lucena',
                             total_price=500, status='Delivered', payment_status='Paid')
        ServiceBooking.objects.create(user=self.customer, service_type='maintenance', scheduled_date='2026-09-01', status='Finished')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.customer).access_token}')
        r = self.client.post('/api/me/close/', {'current_password': 'Garden-pass-2026', 'confirm': 'CLOSE'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.owner).access_token}')

    def test_closed_tab_shows_kept_records_and_nothing_personal(self):
        r = self.client.get('/api/users/', {'page': 1, 'group': 'closed'})
        self.assertEqual(r.data['counts']['closed'], 1)
        row = r.data['results'][0]
        self.assertEqual((row['id'], row['orders'], row['bookings'], row['paid_total']), (self.customer.id, 1, 1, 500.0))
        self.assertIsNotNone(row['closed_at'])
        self.assertNotIn('username', row)
        self.assertNotIn('email', row)
        # Not mixed in with the open accounts
        customers = self.client.get('/api/users/', {'page': 1, 'group': 'customers'}).data
        self.assertEqual([u['id'] for u in customers['results']], [self.other.id])
        self.assertEqual(customers['counts']['all'], 2)   # owner + ben

    def test_closed_account_cant_be_revived_or_deleted(self):
        url = f'/api/users/{self.customer.id}/'
        self.assertEqual(self.client.patch(url, {'is_active': True}, format='json').status_code, 400)
        self.assertEqual(self.client.delete(url).status_code, 400)
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.is_active)

    def test_an_account_with_orders_or_bookings_is_never_hard_deleted(self):
        from apps.library.models import Order
        Order.objects.create(user=self.other, customer_name='Ben', customer_email='b@example.com', customer_address='Tayabas',
                             total_price=100, status='Delivered')
        r = self.client.delete(f'/api/users/{self.other.id}/')
        self.assertEqual(r.status_code, 400)
        self.assertIn('Deactivate it instead', r.data['error'])
        empty = User.objects.create_user(username='nobody', password='Garden-pass-2026')
        self.assertEqual(self.client.delete(f'/api/users/{empty.id}/').status_code, 204)


class SignOutEverywhereTests(APITestCase):
    """jwt_session.py / signout.py: raising the session version ends every token issued before, at once."""

    def setUp(self):
        self.user = User.objects.create_user(username='tess', password='Garden-pass-2026', email='tess@example.com')

    def _login(self):
        r = self.client.post('/api/token/', {'username': 'tess', 'password': 'Garden-pass-2026'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def _me(self, access):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        return self.client.get('/api/me/')

    def test_other_devices_are_signed_out_and_this_one_stays(self):
        phone, laptop = self._login(), self._login()
        self.assertEqual(self._me(phone['access']).status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {laptop["access"]}')
        r = self.client.post('/api/me/sign-out-everywhere/')
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(r.data['signed_out_everywhere_at'])
        fresh = r.data['tokens']
        # The phone's access token stops working at once (not after it expires), and so does its refresh
        r = self._me(phone['access'])
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.data['code'], 'session_ended')
        self.client.credentials()
        self.assertEqual(self.client.post('/api/token/refresh/', {'refresh': phone['refresh']}, format='json').status_code, 401)
        self.assertEqual(self._me(laptop['access']).status_code, 401)   # the laptop's old token too
        # The device that asked carries on with its fresh tokens, and can refresh them
        self.assertEqual(self._me(fresh['access']).status_code, 200)
        self.client.credentials()
        self.assertEqual(self.client.post('/api/token/refresh/', {'refresh': fresh['refresh']}, format='json').status_code, 200)
        # Signing in again works as usual
        self.assertEqual(self._me(self._login()['access']).status_code, 200)

    def test_changing_the_password_signs_out_the_other_devices(self):
        other, mine = self._login(), self._login()
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {mine["access"]}')
        r = self.client.post('/api/me/password/', {'current_password': 'Garden-pass-2026', 'new_password': 'Fresh-garden-2027'}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._me(other['access']).status_code, 401)
        self.assertEqual(self._me(r.data['tokens']['access']).status_code, 200)

    def test_tokens_from_before_still_work_until_someone_signs_out(self):
        # Tokens without the "sv" claim (issued before this feature) count as version 0
        legacy = str(RefreshToken.for_user(self.user).access_token)
        self.assertEqual(self._me(legacy).status_code, 200)
        self.client.post('/api/me/sign-out-everywhere/')
        self.assertEqual(self._me(legacy).status_code, 401)
