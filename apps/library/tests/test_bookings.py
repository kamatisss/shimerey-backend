"""Service bookings: edit rules, dates, blocked days and work orders."""
from datetime import timedelta
from unittest.mock import patch
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
from django.test import override_settings
from apps.library.models import InventoryItem
from .helpers import QUEZON_ADDRESS


@override_settings(NOTIFY_EMAIL_ASYNC=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class BookingEditRulesTests(APITestCase):
    """Status only moves through update_status; crew never edit or delete bookings; staff cancel, never delete."""

    def setUp(self):
        import datetime
        from apps.library.models import ProjectPayment, ProjectTracker, ServiceBooking, StaffProfile
        self.Booking = ServiceBooking
        self.owner = User.objects.create_superuser(username='owner', password='pw', email='o@example.com')
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw')
        self.booking = self.Booking.objects.create(user=self.customer, service_type='maintenance', status='Preparing',
                                                     scheduled_date=datetime.date.today() + datetime.timedelta(days=3))
        self.booking.assigned_crew.add(self.crew)
        tracker = ProjectTracker.objects.create(booking=self.booking, total_price=5000, remaining_balance=3000)
        from django.utils import timezone
        ProjectPayment.objects.create(project=tracker, amount=2000,   # today at midnight, local time
                                      paid_at=timezone.make_aware(datetime.datetime.combine(datetime.date.today(), datetime.time.min)))
        self.url = f'/api/bookings/{self.booking.id}/'

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _status(self):
        return self.Booking.objects.get(pk=self.booking.pk).status

    def test_crew_cannot_skip_sign_off_or_edit(self):
        self._as(self.crew)
        r = self.client.patch(self.url, {'status': 'Finished'}, format='json')
        self.assertEqual(r.status_code, 403)
        r = self.client.patch(self.url, {'scheduled_date': '2030-01-01', 'staff_notes': 'x'}, format='json')
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self._status(), 'Preparing')
        # Their real route still works and keeps its own rules
        r = self.client.patch(f'{self.url}update_status/', {'status': 'Finished'}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_status_never_changes_through_a_plain_edit(self):
        for user in (self.office, self.owner, self.customer):
            self._as(user)
            r = self.client.patch(self.url, {'status': 'Finished'}, format='json')
            self.assertEqual(r.status_code, 200, user.username)          # other fields may still be edited
            self.assertEqual(self._status(), 'Preparing', user.username)
        # A new booking can't start out finished either
        r = self.client.post('/api/bookings/', {'service_type': 'maintenance', 'scheduled_date': '2030-01-02',
                                                 'status': 'Finished'}, format='json')
        if r.status_code == 201:
            self.assertEqual(self.Booking.objects.get(pk=r.data['id']).status, 'Pending')
        # The office still moves it the proper way
        self._as(self.office)
        self.assertEqual(self.client.patch(f'{self.url}update_status/', {'status': 'Cancelled', 'reason': 'Duplicate booking'}, format='json').status_code, 200)
        self.assertEqual(self._status(), 'Cancelled')

    def test_staff_never_delete_a_booking(self):
        from apps.library.models import ProjectPayment
        self._as(self.crew)
        self.assertEqual(self.client.delete(self.url).status_code, 403)
        for user in (self.office, self.owner):
            self._as(user)
            r = self.client.delete(self.url)
            self.assertEqual(r.status_code, 405, user.username)
            self.assertIn('Cancel the booking instead', r.data['error'])
        self.assertTrue(self.Booking.objects.filter(pk=self.booking.pk).exists())
        self.assertEqual(ProjectPayment.objects.filter(project__booking=self.booking).count(), 1)   # the money record stays
        # The customer's own cancel is unchanged: kept, marked Cancelled
        self._as(self.customer)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertEqual(self._status(), 'Cancelled')

    # ── Phase 2: cancel with a reason, send back with a note, the dialogs' checklist ──

    def _request(self, label='Balance', amount=1000, status_='PENDING'):
        import secrets
        from apps.library.models import ProjectPaymentRequest
        return ProjectPaymentRequest.objects.create(project=self.booking.tracker, label=label, amount=amount,
                                                    status=status_, token=secrets.token_urlsafe(24))

    def test_cancel_needs_a_reason_the_customer_sees(self):
        from apps.library.models import ActivityLog, Notification
        link = self._request()
        paid = self._request('Downpayment', 2000, 'PAID')
        self._as(self.office)
        url = f'{self.url}update_status/'
        r = self.client.patch(url, {'status': 'Cancelled'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('Customer asked to cancel', r.data['reasons'])
        self.assertEqual(self.client.patch(url, {'status': 'Cancelled', 'reason': 'Other'}, format='json').status_code, 400)
        self.assertEqual(self._status(), 'Preparing')

        r = self.client.patch(url, {'status': 'Cancelled', 'reason': 'Weather or site not ready', 'note': ' Flooded  yard '},
                              format='json')
        self.assertEqual(r.status_code, 200, r.data)
        b = self.Booking.objects.get(pk=self.booking.pk)
        self.assertEqual((b.status, b.cancel_reason), ('Cancelled', 'Weather or site not ready — Flooded yard'))
        self.assertIsNotNone(b.cancelled_at)
        link.refresh_from_db(); paid.refresh_from_db()
        self.assertEqual((link.status, paid.status, r.data['withdrawn_requests']), ('CANCELLED', 'PAID', 1))
        notice = Notification.objects.get(user=self.customer, kind='booking_cancelled')
        self.assertIn('Weather or site not ready — Flooded yard', notice.message)
        self.assertTrue(Notification.objects.filter(user=self.crew, kind='job_cancelled').exists())
        entry = ActivityLog.objects.get(action='booking_cancelled')
        self.assertIn('reason: Weather or site not ready', entry.summary)
        self.assertIn('1 open payment link cancelled', entry.summary)
        # The customer sees why in their booking too
        self._as(self.customer)
        self.assertEqual(self.client.get(self.url).data['cancel_reason'], 'Weather or site not ready — Flooded yard')

    def test_no_payments_on_a_cancelled_booking(self):
        link = self._request()
        # Even a link left PENDING somehow (data from before this change) is refused once the booking is cancelled
        self.Booking.objects.filter(pk=self.booking.pk).update(status='Cancelled')
        self.client.credentials()
        r = self.client.post(f'/api/project-payments/{link.token}/checkout/')
        self.assertEqual(r.status_code, 400)
        self.assertIn('was cancelled', r.data['error'])

    def test_customer_cancel_is_recorded_and_withdraws_links(self):
        link = self._request()
        self._as(self.customer)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        b = self.Booking.objects.get(pk=self.booking.pk)
        link.refresh_from_db()
        self.assertEqual((b.cancel_reason, link.status), ('Cancelled by the customer', 'CANCELLED'))

    def test_send_back_needs_a_note(self):
        from apps.library.models import ActivityLog
        self.Booking.objects.filter(pk=self.booking.pk).update(status='For Review')
        self._as(self.office)
        url = f'{self.url}update_status/'
        r = self.client.patch(url, {'status': 'Installing', 'note': '  '}, format='json')
        self.assertEqual((r.status_code, self._status()), (400, 'For Review'))
        self.assertEqual(self.client.patch(url, {'status': 'Installing', 'note': 'Mulch the front bed'}, format='json').status_code, 200)
        self.assertIn('Mulch the front bed', ActivityLog.objects.get(action='job_sent_back').summary)

    def test_checklist_for_the_dialogs(self):
        from apps.library.models import ProjectHistoryLog
        self._request('Balance', 3000)
        ProjectHistoryLog.objects.create(project=self.booking.tracker, status_reached='PENDING',
                                         remarks='Problem reported by the crew: Weather (rain or storm) — heavy rain')
        self._as(self.crew)
        self.assertEqual(self.client.get(f'{self.url}checklist/').status_code, 403)
        self._as(self.office)
        d = self.client.get(f'{self.url}checklist/').data
        self.assertEqual(d['money'], {'total': 5000.0, 'paid': 2000.0, 'remaining': 3000.0,
                                      'open_requests': [{'label': 'Balance', 'amount': 3000.0}]})
        self.assertEqual(d['photos'], {'BEFORE': 0, 'DURING': 0, 'AFTER': 0})
        self.assertEqual(d['stages']['missing'], ['Site prep', 'Installation', 'Final inspection'])
        self.assertEqual(d['problems'][0]['text'], 'Weather (rain or storm) — heavy rain')
        self.assertEqual(d['crew_names'], ['crew'])
        self.assertTrue(d['blockers'])

    # ── Phase 3: reschedule, reopen, edit details ──

    def _reschedule(self, **body):
        return self.client.post(f'{self.url}reschedule/', body, format='json')

    def test_reschedule_with_a_reason_tells_customer_and_crew(self):
        import datetime
        from apps.library.models import ActivityLog, BlackoutDate, Notification
        today = datetime.date.today()
        day = today + datetime.timedelta(days=10)
        self._as(self.crew)
        self.assertEqual(self._reschedule(scheduled_date=str(day), reason='x').status_code, 403)
        self._as(self.office)
        self.assertIn('reason', self._reschedule(scheduled_date=str(day)).data)
        self.assertIn('scheduled_date', self._reschedule(scheduled_date=str(today - datetime.timedelta(days=1)), reason='x').data)
        BlackoutDate.objects.create(date=day + datetime.timedelta(days=1))
        r = self._reschedule(scheduled_date=str(day + datetime.timedelta(days=1)), reason='x')
        self.assertIn('blocked in Availability', r.data['scheduled_date'])
        self.assertEqual(self._reschedule(scheduled_date=str(day), preferred_time='midnight', reason='x').status_code, 400)
        # The crew member already has another job that day: a warning, not a block
        other = self.Booking.objects.create(user=self.customer, service_type='maintenance', scheduled_date=day, status='Preparing')
        other.assigned_crew.add(self.crew)

        r = self._reschedule(scheduled_date=str(day), preferred_time='afternoon', reason='Delivery of plants is late')
        self.assertEqual(r.status_code, 200, r.data)
        b = self.Booking.objects.get(pk=self.booking.pk)
        self.assertEqual((b.scheduled_date, b.preferred_time), (day, 'afternoon'))
        self.assertEqual(r.data['crew_busy'], [{'name': 'crew', 'jobs': 1}])
        msg = Notification.objects.get(user=self.customer, kind='booking_rescheduled').message
        self.assertIn('the afternoon (1PM–5PM): Delivery of plants is late', msg)
        self.assertTrue(Notification.objects.filter(user=self.crew, kind='job_rescheduled').exists())
        self.assertIn('reason: Delivery of plants is late', ActivityLog.objects.get(action='booking_rescheduled').summary)
        self.assertIn('same date and time', self._reschedule(scheduled_date=str(day), preferred_time='afternoon', reason='x').data['error'])
        # Only open bookings move
        self.Booking.objects.filter(pk=self.booking.pk).update(status='For Review')
        self.assertIn('finished the work', self._reschedule(scheduled_date=str(day), reason='x').data['error'])

    def test_office_edits_details_but_moves_dates_only_with_reschedule(self):
        from apps.library.models import ActivityLog, Notification
        self._as(self.office)
        r = self.client.patch(self.url, {'scheduled_date': '2031-01-05'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('Use Reschedule', str(r.data))
        r = self.client.patch(self.url, {'contact_number': '09171234567', 'notes': 'Gate code 1234', 'address': QUEZON_ADDRESS},
                              format='json')
        self.assertEqual(r.status_code, 200, r.data)
        entry = ActivityLog.objects.get(action='booking_details_changed')
        self.assertEqual(entry.details['fields'], ['contact number', 'customer notes', 'address'])
        self.assertTrue(Notification.objects.filter(user=self.customer, kind='booking_changed').exists())
        self.assertTrue(Notification.objects.filter(user=self.crew, kind='job_rescheduled').exists())
        # The customer still moves their own date the usual way
        self._as(self.customer)
        self.assertEqual(self.client.patch(self.url, {'scheduled_date': '2031-01-05'}, format='json').status_code, 200)

    def test_reopen_a_cancelled_booking(self):
        from apps.library.models import ActivityLog, Notification
        self._as(self.office)
        url = f'{self.url}update_status/'
        self.client.patch(url, {'status': 'Cancelled', 'reason': 'Duplicate booking'}, format='json')
        r = self.client.patch(url, {'status': 'Preparing'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('can only be reopened', r.data['error'])
        r = self.client.patch(url, {'status': 'Pending', 'note': 'Not a duplicate after all'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        b = self.Booking.objects.get(pk=self.booking.pk)
        self.assertEqual((b.status, b.cancel_reason, b.cancelled_at, b.assigned_crew.count()), ('Pending', '', None, 0))
        self.assertIn('active again: Not a duplicate after all',
                      Notification.objects.get(user=self.customer, kind='booking_reopened').message)
        self.assertIn('it was cancelled: Duplicate booking', ActivityLog.objects.get(action='booking_reopened').summary)

    # ── Phase 4: the booking's history ──

    def test_history_tells_the_whole_story(self):
        import datetime
        from apps.library.models import ProjectHistoryLog
        tracker = self.booking.tracker
        ProjectHistoryLog.objects.create(project=tracker, status_reached='PENDING', trigger_user=self.office,
                                         remarks='Project created from customer booking.')
        ProjectHistoryLog.objects.create(project=tracker, status_reached='PENDING', trigger_user=self.office,
                                         remarks='Payment recorded: ₱2,000.00 (cash)')
        ProjectHistoryLog.objects.create(project=tracker, status_reached='PENDING', trigger_user=self.crew,
                                         remarks='Problem reported by the crew: Weather (rain or storm)')
        # The customer moves it, the office changes the crew and moves it again, the crew finish a stage,
        # then the office cancels and reopens it
        self._as(self.customer)
        self.client.patch(self.url, {'scheduled_date': str(datetime.date.today() + datetime.timedelta(days=5))}, format='json')
        self._as(self.office)
        self.client.post(f'{self.url}assign_crew/', {'crew_ids': []}, format='json')
        self.client.post(f'{self.url}assign_crew/', {'crew_ids': [self.crew.id]}, format='json')
        self.client.post(f'{self.url}reschedule/', {'scheduled_date': str(datetime.date.today() + datetime.timedelta(days=9)),
                                                    'reason': 'Plants arrive late'}, format='json')
        from django.utils import timezone
        from apps.library.models import Attendance
        Attendance.objects.create(staff=self.crew, booking=self.booking, clock_in_time=timezone.now())   # on site
        self._as(self.crew)
        r = self.client.patch(f'{self.url}update_milestone/', {'phase': 'site_prep', 'completion_pct': 100,
                                                                'proof_photo_url': '/media/x.jpg'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self._as(self.office)
        self.client.patch(f'{self.url}update_status/', {'status': 'Cancelled', 'reason': 'Duplicate booking'}, format='json')
        self.client.patch(f'{self.url}update_status/', {'status': 'Pending', 'note': 'Not a duplicate'}, format='json')
        self.client.patch(f'{self.url}update_status/', {'status': 'Preparing'}, format='json')

        for user in (self.crew, self.customer):
            self._as(user)
            self.assertEqual(self.client.get(f'{self.url}history/').status_code, 403)
        self._as(self.office)
        rows = self.client.get(f'{self.url}history/').data['results']
        kinds = [r['kind'] for r in rows]
        self.assertEqual(kinds[0], 'booking_confirmed')                                  # newest first
        self.assertEqual(kinds[-1], 'booked')                                            # the booking itself, oldest
        booked_for = datetime.date.today() + datetime.timedelta(days=3)                    # setUp's date, before both moves
        self.assertEqual(rows[-1]['text'], f'Booked Maintenance for {booked_for:%b %d, %Y}')
        for k in ('booking_rescheduled', 'crew_changed', 'stage_done', 'booking_cancelled', 'booking_reopened',
                  'money', 'problem'):
            self.assertIn(k, kinds, k)
        by = {(r['kind'], r['group']) for r in rows}
        self.assertIn(('booking_rescheduled', 'customer'), by)                            # the customer's own move
        self.assertIn(('booking_rescheduled', 'office'), by)
        self.assertIn(('stage_done', 'crew'), by)
        self.assertIn(('problem', 'crew'), by)
        cancel = next(r for r in rows if r['kind'] == 'booking_cancelled')
        self.assertEqual((cancel['reason'], cancel['by']), ('Duplicate booking', 'office'))
        self.assertNotIn('#', cancel['text'])                                            # "the booking", not its number
        self.assertNotIn('reason:', cancel['text'])                                      # the reason has its own line
        moved = next(r for r in rows if r['kind'] == 'booking_rescheduled' and r['group'] == 'office')
        self.assertEqual(moved['reason'], 'Plants arrive late')
        texts = [r['text'] for r in rows]
        self.assertNotIn('Project created from customer booking.', texts)
        self.assertIn('Crew for the booking: removed crew', texts)
        self.assertTrue(any('work started' in t for t in texts))                      # the first stage started the job


class WorkOrderPdfTests(APITestCase):
    """The crew work order prints prices with the peso sign, and still builds without a peso font."""

    def setUp(self):
        from datetime import date
        from apps.library.models import GardenDesign, InventoryItem, ServiceBooking
        self.admin = User.objects.create_user(username='woadmin', password='pw', is_staff=True, is_superuser=True)
        customer = User.objects.create_user(username='wocustomer', password='pw')
        palm = InventoryItem.objects.create(name='Palm', category='plant', unit_price=500, stock_quantity=5)
        design = GardenDesign.objects.create(
            user=customer, name='WO design', placed_items=[{'plant_id': str(palm.id), 'x': 2, 'z': 3}],
            plant_breakdown=[{'plant_id': str(palm.id), 'name': 'Palm', 'quantity': 2, 'unit_price': 500, 'subtotal': 1000}],
            dimensions={'width': 10, 'length': 10}, total_cost=1000)
        self.booking = ServiceBooking.objects.create(user=customer, service_type='consultation', scheduled_date=date.today(), design=design)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.admin).access_token}')

    def _get(self):
        return self.client.get(f'/api/bookings/{self.booking.id}/generate_pdf/')

    def test_builds_with_the_peso_font(self):
        r = self._get()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b'%PDF'))

    def test_builds_on_a_server_without_a_peso_font(self):
        from unittest import mock
        from apps.library import proposal
        with mock.patch.object(proposal, '_fonts', ('Helvetica', 'Helvetica-Bold', 'PHP ')):
            r = self._get()
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.content.startswith(b'%PDF'))
            pdf = proposal.build_proposal(self.booking.design, self.admin, {})
            self.assertTrue(pdf.startswith(b'%PDF'))


class BlackoutReasonTests(APITestCase):
    """The office can give a closed day a reason; only office and owner ever see it."""

    def setUp(self):
        from apps.library.models import BlackoutDate, StaffProfile
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw')
        self.owner = User.objects.create_superuser(username='owner', password='pw', email='o@example.com')
        self.day = BlackoutDate.objects.create(date='2030-01-02', reason='Owner away')
        self.url = '/api/blackout-dates/'

    def _as(self, user):
        self.client.credentials(**({'HTTP_AUTHORIZATION': f'Bearer {RefreshToken.for_user(user).access_token}'} if user else {}))

    def test_reason_is_office_only(self):
        for who in (None, self.customer, self.crew):
            self._as(who)
            rows = self.client.get(self.url).data
            self.assertEqual(rows, [{'id': self.day.id, 'date': '2030-01-02'}], who)
        for who in (self.office, self.owner):
            self._as(who)
            self.assertEqual(self.client.get(self.url).data[0]['reason'], 'Owner away')

    def test_office_sets_and_edits_a_reason(self):
        self._as(self.office)
        r = self.client.post(self.url, {'date': '2030-01-03', 'reason': '  Town   fiesta  '}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['reason'], 'Town fiesta')
        r = self.client.patch(f'{self.url}{r.data["id"]}/', {'reason': 'Heavy rain'}, format='json')
        self.assertEqual(r.data['reason'], 'Heavy rain')
        self.assertEqual(self.client.post(self.url, {'date': '2030-01-04', 'reason': 'x' * 256}, format='json').status_code, 400)
        self._as(self.crew)
        self.assertEqual(self.client.patch(f'{self.url}{self.day.id}/', {'reason': 'y'}, format='json').status_code, 403)


class BookingLeadTimeTests(APITestCase):
    """Panel revision 7: customers book at the earliest today + N days (BusinessProfile.min_lead_days, set by
    the owner). Edits that keep the date are never blocked, and the office's Reschedule may still pick today."""

    def setUp(self):
        from django.utils import timezone
        from apps.library.models import BusinessProfile, ServiceBooking, StaffProfile
        self.owner = User.objects.create_superuser('owner', 'owner@example.com', 'pw')
        self.office = User.objects.create_user('office', 'office@example.com', 'pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.customer = User.objects.create_user('cust', 'cust@example.com', 'pw')
        self.bp = BusinessProfile.current()
        self.bp.min_lead_days = 2
        self.bp.save()
        self.today = timezone.localdate()
        # Booked earlier, now only a day away: still editable (notes) without moving it
        self.near = ServiceBooking.objects.create(user=self.customer, service_type='maintenance',
                                                  scheduled_date=self.today + timedelta(days=1), status='Pending')

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _book(self, days):
        self._as(self.customer)
        return self.client.post('/api/bookings/', {'service_type': 'maintenance', 'address': QUEZON_ADDRESS,
                                                   'scheduled_date': str(self.today + timedelta(days=days))}, format='json')

    def test_customer_books_from_today_plus_n(self):
        for days in (-1, 0, 1):
            r = self._book(days)
            self.assertEqual(r.status_code, 400, (days, r.data))
            first = self.today + timedelta(days=2)
            self.assertIn(f'{first:%a, %b} {first.day}', str(r.data['scheduled_date']))
        self.assertEqual(self._book(2).status_code, 201)

    def test_zero_allows_same_day(self):
        self.bp.min_lead_days = 0
        self.bp.save()
        self.assertEqual(self._book(0).status_code, 201)
        self.assertEqual(self._book(-1).status_code, 400)   # never the past

    def test_customer_cannot_move_a_booking_closer_but_can_edit_other_details(self):
        self._as(self.customer)
        url = f'/api/bookings/{self.near.id}/'
        r = self.client.patch(url, {'scheduled_date': str(self.today)}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        r = self.client.patch(url, {'notes': 'Gate is blue', 'scheduled_date': str(self.near.scheduled_date)}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.client.patch(url, {'scheduled_date': str(self.today + timedelta(days=3))}, format='json').status_code, 200)

    def test_office_reschedule_is_not_limited(self):
        self._as(self.office)
        r = self.client.post(f'/api/bookings/{self.near.id}/reschedule/',
                             {'scheduled_date': str(self.today), 'reason': 'Urgent: storm damage'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)

    def test_only_the_owner_sets_it_within_limits(self):
        from apps.library.models import ActivityLog, BusinessProfile
        self.assertEqual(self.client.get('/api/business/').data['min_lead_days'], 2)   # public: the date pickers read it
        self._as(self.office)
        self.assertEqual(self.client.patch('/api/business/', {'min_lead_days': 0}, format='json').status_code, 403)
        self._as(self.owner)
        for bad in (-1, 61, 'two', '', None, 1.5):
            r = self.client.patch('/api/business/', {'min_lead_days': bad}, format='json')
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn('min_lead_days', r.data)
        r = self.client.patch('/api/business/', {'min_lead_days': '5'}, format='json')
        self.assertEqual((r.status_code, r.data['min_lead_days']), (200, 5))
        self.assertEqual(BusinessProfile.current().min_lead_days, 5)
        self.assertIn('notice', ActivityLog.objects.get(action='business_profile_changed').summary)

    def test_uses_the_manila_day(self):
        import datetime as dt
        from django.utils import timezone
        # 11:30 PM on Dec 3 in UTC is already Dec 4 in Manila: the earliest day counts from the Manila date
        late = timezone.make_aware(dt.datetime(2026, 12, 3, 23, 30), dt.timezone.utc)
        with patch('django.utils.timezone.now', return_value=late):
            self._as(self.customer)
            r = self.client.post('/api/bookings/', {'service_type': 'maintenance', 'address': QUEZON_ADDRESS,
                                                    'scheduled_date': '2026-12-05'}, format='json')
        self.assertEqual(r.status_code, 400, r.data)
        self.assertIn('Sun, Dec 6', str(r.data['scheduled_date']))
