"""Field crew: job work, offline actions, tracking, shifts, setting out and scheduling."""
from datetime import timedelta
from rest_framework import status
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
import tempfile
from django.test import override_settings
from apps.library.models import InventoryItem
from .helpers import MoneyControlBase, QUEZON_ADDRESS, TEMP_MEDIA, _photo_with_gps, finish_crew_work


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix='fieldwork-tests-'))
class FieldWorkTests(APITestCase):
    """Crew job rules (field_work.py): when a job can start, who updates which stage, the sign-off gate."""

    def test_saved_plant_list_counts_specimens_apart(self):
        """A Studio save counts specimen-size plants as their own row, at the specimen price."""
        from apps.library import field_work
        from apps.library.models import InventoryItem
        hib = InventoryItem.objects.create(name='Hibiscus', category='plant', unit_price=150, stock_quantity=9,
                                           specimen_price=450, specimen_height=1.2)
        rows = field_work.plant_breakdown_for([
            {'productId': hib.id, 'position': {'x': 0, 'z': 0}},
            {'productId': hib.id, 'position': {'x': 1, 'z': 0}, 'size': 'specimen'},
            {'productId': hib.id, 'position': {'x': 2, 'z': 0}, 'size': 'specimen'},
        ])
        by = {(r['name'], r.get('size', '')): r for r in rows}
        self.assertEqual(by[('Hibiscus', '')]['quantity'], 1)
        self.assertEqual((by[('Hibiscus — specimen size', 'specimen')]['quantity'],
                          by[('Hibiscus — specimen size', 'specimen')]['unit_price']), (2, 450.0))

    def setUp(self):
        from django.utils import timezone
        from apps.library.models import ServiceBooking, StaffProfile
        self.today = timezone.localdate()
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw')
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='Softscape',
                                                     scheduled_date=self.today, status='Preparing')
        self.booking.assigned_crew.add(self.crew)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _start(self):
        self._as(self.crew)
        return self.client.post('/api/attendance/clock_in/', {'booking_id': self.booking.id}, format='json')

    def _stage(self, phase, pct=100, proof='http://testserver/media/p.jpg'):
        return self.client.patch(f'/api/bookings/{self.booking.id}/update_milestone/',
                                 {'phase': phase, 'completion_pct': pct, 'proof_photo_url': proof}, format='json')

    def test_a_job_starts_only_once_confirmed_and_due(self):
        from datetime import timedelta
        self.booking.status = 'Pending'
        self.booking.save()
        self.assertIn('not confirmed', self._start().data['error'])
        self.booking.status, self.booking.scheduled_date = 'Preparing', self.today + timedelta(days=3)
        self.booking.save()
        self.assertIn('You can start it that day', self._start().data['error'])
        self.booking.scheduled_date = self.today
        self.booking.save()
        self.assertEqual(self._start().status_code, 201)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, 'Installing')

    def test_multi_day_jobs_continue_on_later_days(self):
        from datetime import timedelta
        self.booking.status, self.booking.scheduled_date = 'Installing', self.today - timedelta(days=2)
        self.booking.save()
        self.assertEqual(self._start().status_code, 201)

    def test_crew_stage_rules(self):
        self._as(self.crew)
        self.assertEqual(self._stage('site_prep').status_code, 400)                  # not on the job yet
        self._start()
        self.assertEqual(self._stage('design_contract').status_code, 403)            # the office's stage
        self.assertIn('photo', self._stage('site_prep', proof='').data['error'])     # needs a photo
        self.assertEqual(self._stage('site_prep').status_code, 200)
        self.assertEqual(self._stage('site_prep', pct=0, proof='').status_code, 200)  # undo is fine
        self._as(self.office)
        self.assertEqual(self._stage('design_contract', proof='').status_code, 200)  # office ticks it

    def test_sign_off_gate(self):
        self._start()
        r = self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'For Review'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(len(r.data['blockers']), 2)                                 # stages + after photo
        self.assertIn('Site prep, Installation, Final inspection', r.data['blockers'][0])
        finish_crew_work(self.booking, with_after_photo=False)
        listed = self.client.get('/api/bookings/').data
        self.assertEqual(listed[0]['sign_off_blockers'], ['Add at least one After photo of the finished garden.'])
        r = self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'For Review'}, format='json')
        self.assertEqual(r.data['blockers'], ['Add at least one After photo of the finished garden.'])
        finish_crew_work(self.booking)
        r = self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'For Review'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)


@override_settings(NOTIFY_EMAIL_ASYNC=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class CrewFieldExtrasTests(APITestCase):
    """Crew field extras: "On my way", job problem reports, and the What to bring list."""

    def setUp(self):
        from django.utils import timezone
        from apps.library.models import GardenDesign, InventoryItem, ServiceBooking, StaffProfile
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True, first_name='Jun')
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.other = User.objects.create_user(username='crew2', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.other, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='maria', password='pw', email='maria@example.com')
        self.palm = InventoryItem.objects.create(name='Palm', category='plant', unit_price=500, stock_quantity=9)
        self.fern = InventoryItem.objects.create(name='Fern', category='plant', unit_price=80, stock_quantity=50)
        self.bench = InventoryItem.objects.create(name='Bench', category='furniture', unit_price=3000, stock_quantity=3)
        design = GardenDesign.objects.create(name='D', user=self.customer, placed_items=[
            {'plant_id': str(self.palm.id), 'x': 1, 'z': 1}, {'plant_id': str(self.palm.id), 'x': 2, 'z': 1},
            {'plant_id': str(self.fern.id), 'x': 3, 'z': 1},
            {'productId': self.bench.id, 'position': {'x': 0, 'z': 0}},                     # Studio format
            {'plant_id': str(self.palm.id), 'x': 5, 'z': 5, 'is_existing': True},           # already on site
        ])
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Preparing',
                                                     scheduled_date=timezone.localdate(), service_address='12 Rizal St',
                                                     design=design)
        self.booking.assigned_crew.add(self.crew)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _on_my_way(self, eta=30):
        return self.client.post(f'/api/bookings/{self.booking.id}/on_my_way/', {'eta_minutes': eta}, format='json')

    def test_on_my_way_tells_the_customer_once(self):
        from django.core import mail
        from apps.library.models import Notification
        self._as(self.crew)
        self.assertEqual(self._on_my_way(eta=25).status_code, 400)                    # not one of the choices
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self._on_my_way().status_code, 200)
        n = Notification.objects.get(user=self.customer, kind='crew_on_the_way')
        self.assertIn('Jun from Garden Studio is on the way to 12 Rizal St', n.message)
        self.assertIn('about 30 minutes', n.message)
        self.assertEqual([m.to for m in mail.outbox], [['maria@example.com']])
        again = self._on_my_way()
        self.assertEqual(again.status_code, 400)
        self.assertIn('already told', again.data['error'])
        self._as(self.other)                                                             # not their job
        self.assertEqual(self._on_my_way().status_code, 404)

    def test_on_my_way_only_for_jobs_that_can_start(self):
        self.booking.status = 'Pending'
        self.booking.save()
        self._as(self.crew)
        self.assertIn('not confirmed', self._on_my_way().data['error'])

    def test_job_problem_reaches_the_office_and_the_history(self):
        from apps.library.models import Notification, ProjectHistoryLog, ProjectTracker
        ProjectTracker.objects.create(booking=self.booking, total_price=0, remaining_balance=0)
        self._as(self.crew)
        url = f'/api/bookings/{self.booking.id}/report_problem/'
        self.assertEqual(self.client.post(url, {'reason': ''}, format='json').status_code, 400)
        r = self.client.post(url, {'reason': 'Customer not home', 'note': 'Gate locked, no answer'}, format='json')
        self.assertEqual(r.status_code, 200)
        n = Notification.objects.get(user=self.office, kind='job_problem')
        self.assertIn('Customer not home', n.message)
        self.assertIn('Gate locked', n.message)
        self.assertTrue(n.link.endswith(f'open={self.booking.id}'))
        self.assertTrue(ProjectHistoryLog.objects.filter(remarks__contains='Customer not home').exists())

    def test_what_to_bring_counts_what_is_placed(self):
        self._as(self.crew)
        [job] = self.client.get('/api/bookings/').data
        self.assertEqual([(m['name'], m['quantity']) for m in job['materials']], [('Palm', 2), ('Fern', 1), ('Bench', 1)])


class OfflineCrewActionTests(MoneyControlBase):
    """Crew actions sent late from a phone that was offline: real times, and never done twice."""

    def setUp(self):
        super().setUp()
        from django.utils import timezone
        from apps.library.models import ServiceBooking
        self.job = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Preparing',
                                                 scheduled_date=timezone.localdate())
        self.job.assigned_crew.add(self.crew)

    def _post(self, url, body=None, key=None, at=None):
        extra = {}
        if key:
            extra['HTTP_IDEMPOTENCY_KEY'] = key
        if at:
            extra['HTTP_X_ACTION_TIME'] = at.isoformat()
        return self.client.post(url, body or {}, format='json', **extra)

    def test_clock_in_and_out_keep_the_real_times(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.models import Attendance
        self._as(self.crew)
        started = timezone.now() - timedelta(minutes=40)
        r = self._post('/api/attendance/clock_in/', {'booking_id': self.job.id}, key='k' * 20, at=started)
        self.assertEqual(r.status_code, 201, r.data)
        a = Attendance.objects.get()
        self.assertLess(abs((a.clock_in_time - started).total_seconds()), 1)
        r = self._post('/api/attendance/clock_out/', {}, key='o' * 20, at=started + timedelta(minutes=30))
        self.assertEqual(r.status_code, 200, r.data)
        a.refresh_from_db()
        self.assertEqual(round(a.total_hours, 2), 0.5)

    def test_unbelievable_times_fall_back_to_now(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.models import Attendance
        self._as(self.crew)
        self._post('/api/attendance/clock_in/', {'booking_id': self.job.id}, at=timezone.now() + timedelta(hours=3))
        self.assertLess(abs((Attendance.objects.get().clock_in_time - timezone.now()).total_seconds()), 5)
        Attendance.objects.all().delete()
        self._post('/api/attendance/clock_in/', {'booking_id': self.job.id}, at=timezone.now() - timedelta(days=3))
        self.assertLess(abs((Attendance.objects.get().clock_in_time - timezone.now()).total_seconds()), 5)

    def test_same_action_sent_twice_is_done_once(self):
        from apps.library.models import Attendance
        self._as(self.crew)
        first = self._post('/api/attendance/clock_in/', {'booking_id': self.job.id}, key='retry-key-123456')
        again = self._post('/api/attendance/clock_in/', {'booking_id': self.job.id}, key='retry-key-123456')
        self.assertEqual((first.status_code, again.status_code), (201, 201))       # not "already clocked in"
        self.assertEqual(again['Idempotent-Replayed'], 'true')
        self.assertEqual(again.json()['id'], first.json()['id'])
        self.assertEqual(Attendance.objects.count(), 1)
        # Without a key the normal rule applies
        self.assertEqual(self._post('/api/attendance/clock_in/', {'booking_id': self.job.id}).status_code, 400)
        # Someone else can't replay this crew member's answer
        self._as(self.office)
        self.assertEqual(self._post('/api/attendance/clock_in/', {'booking_id': self.job.id}, key='retry-key-123456').status_code, 422)

    def test_delivery_marked_offline_keeps_its_time_and_problem_says_when(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.models import Notification, Order
        order = Order.objects.create(user=self.customer, customer_name='Ana', customer_email='a@x.com', total_price=800,
                                     payment_method='cod', status='Out for Delivery', delivery_crew=self.crew)
        self._as(self.crew)
        handed = timezone.now() - timedelta(hours=2)
        r = self.client.patch(f'/api/orders/{order.id}/update_status/', {'status': 'Delivered'}, format='json',
                              HTTP_IDEMPOTENCY_KEY='deliver-key-12345', HTTP_X_ACTION_TIME=handed.isoformat())
        self.assertEqual(r.status_code, 200, r.data)
        order.refresh_from_db()
        self.assertLess(abs((order.delivered_at - handed).total_seconds()), 1)
        self._post(f'/api/bookings/{self.job.id}/report_problem/', {'reason': 'Customer not home'},
                   key='problem-key-12345', at=timezone.now() - timedelta(minutes=50))
        self.assertTrue(Notification.objects.filter(kind='job_problem', message__contains='sent when the signal came back').exists())

    def test_stage_photo_taken_offline_counts_after_clock_out(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.models import Attendance, ProjectMilestone, ProjectProgressMedia
        self._as(self.crew)
        start = timezone.now() - timedelta(hours=2)
        Attendance.objects.create(staff=self.crew, booking=self.job, clock_in_time=start,
                                  clock_out_time=start + timedelta(hours=1))
        taken = start + timedelta(minutes=45)
        with self.settings(MEDIA_ROOT=TEMP_MEDIA):
            def upload():
                return self.client.post(f'/api/bookings/{self.job.id}/progress-media/',
                                        {'construction_phase': 'DURING', 'file': _photo_with_gps()}, format='multipart',
                                        HTTP_IDEMPOTENCY_KEY='photo-key-123456', HTTP_X_ACTION_TIME=taken.isoformat())
            first, again = upload(), upload()
        self.assertEqual((first.status_code, again.status_code), (201, 201), first.data)
        self.assertEqual(ProjectProgressMedia.objects.count(), 1)              # the resend didn't upload it twice

        def finish(at, key):
            return self.client.patch(f'/api/bookings/{self.job.id}/update_milestone/',
                                     {'phase': 'site_prep', 'completion_pct': 100, 'proof_photo_url': first.json()['file_url']},
                                     format='json', HTTP_IDEMPOTENCY_KEY=key, HTTP_X_ACTION_TIME=at.isoformat())
        # Taken after the shift ended (or with no time at all): not on the job
        self.assertEqual(finish(start + timedelta(minutes=90), 'stage-key-late-1').status_code, 400)
        self.assertEqual(self.client.patch(f'/api/bookings/{self.job.id}/update_milestone/',
                                           {'phase': 'site_prep', 'completion_pct': 100, 'proof_photo_url': 'x'},
                                           format='json').status_code, 400)
        r = finish(taken, 'stage-key-123456')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(ProjectMilestone.objects.get(booking=self.job, phase='site_prep').completion_pct, 100)

    def test_attendance_list_by_period(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.models import Attendance
        now = timezone.now()
        old = Attendance.objects.create(staff=self.crew, clock_in_time=now - timedelta(days=20), clock_out_time=now - timedelta(days=20, hours=-8))
        recent = Attendance.objects.create(staff=self.crew, clock_in_time=now - timedelta(hours=3))
        other = Attendance.objects.create(staff=self.office, clock_in_time=now - timedelta(hours=2))
        week_ago = str(timezone.localdate() - timedelta(days=7))
        self._as(self.owner)
        self.assertEqual({a['id'] for a in self.client.get('/api/attendance/').data}, {old.id, recent.id, other.id})
        r = self.client.get('/api/attendance/', {'from': week_ago, 'to': str(timezone.localdate())})
        self.assertEqual({a['id'] for a in r.data}, {recent.id, other.id})
        self.assertEqual(self.client.get('/api/attendance/', {'from': 'last week'}).status_code, 400)
        self._as(self.crew)   # crew still see only their own shifts
        self.assertEqual({a['id'] for a in self.client.get('/api/attendance/', {'from': week_ago}).data}, {recent.id})

    def test_phone_may_send_the_headers_cross_site(self):
        r = self.client.options('/api/attendance/clock_in/', HTTP_ORIGIN='https://shimereyslandscaping.vercel.app',
                                HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
                                HTTP_ACCESS_CONTROL_REQUEST_HEADERS='authorization,content-type,idempotency-key,x-action-time')
        allowed = r.get('Access-Control-Allow-Headers', '')
        self.assertIn('idempotency-key', allowed)
        self.assertIn('x-action-time', allowed)


class CrewTrackingTests(APITestCase):
    """Live crew positions (on shift only, office only, 30 days) and arrival at the customer's pin."""

    def setUp(self):
        from apps.library.models import StaffProfile
        self.crew = User.objects.create_user(username='rider', password='pw12345!', first_name='Jun', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.other_crew = User.objects.create_user(username='rider2', password='pw12345!', is_staff=True)
        StaffProfile.objects.create(user=self.other_crew, role='FIELD_CREW')
        self.office = User.objects.create_superuser(username='boss', password='pw12345!', email='boss@example.com')
        self.customer = User.objects.create_user(username='cust', password='pw12345!', email='c@example.com')
        self.here = {'lat': 13.9358, 'lng': 121.6129, 'accuracy': 12}

    def _clock_in(self, booking=None):
        from django.utils import timezone
        from apps.library.models import Attendance
        return Attendance.objects.create(staff=self.crew, booking=booking, clock_in_time=timezone.now())

    def _booking(self):
        from apps.library import addresses
        from apps.library.models import ServiceBooking
        from django.utils import timezone
        b = ServiceBooking(user=self.customer, service_type='maintenance', scheduled_date=timezone.localdate(), status='Installing')
        addresses.apply_to_booking(b, addresses.clean_address(QUEZON_ADDRESS))
        b.save()
        b.assigned_crew.set([self.crew])
        return b

    def test_positions_only_on_shift(self):
        url = '/api/crew-location/'
        self.client.force_authenticate(self.crew)
        r = self.client.post(url, self.here, format='json')
        self.assertEqual(r.status_code, 409)                              # not clocked in, no delivery out
        self.assertFalse(r.data['tracking'])
        self._clock_in()
        self.assertEqual(self.client.post(url, self.here, format='json').status_code, 201)
        again = self.client.post(url, self.here, format='json')
        self.assertEqual((again.status_code, again.data['stored']), (200, False))   # 20 s spacing
        self.assertEqual(self.client.post(url, {'lat': 51.5, 'lng': -0.12}, format='json').status_code, 400)  # London
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.client.post(url, self.here, format='json').status_code, 403)

    def test_a_rider_out_on_a_delivery_is_on_shift(self):
        from apps.library.models import Order
        Order.objects.create(customer_name='A', customer_email='a@example.com', total_price=500, payment_method='cod',
                             customer_address='x', delivery_crew=self.crew, status='Out for Delivery')
        self.client.force_authenticate(self.crew)
        self.assertEqual(self.client.post('/api/crew-location/', self.here, format='json').status_code, 201)

    def test_office_live_map_and_retention(self):
        import datetime
        from django.utils import timezone
        from apps.library.models import CrewLocation
        b = self._booking()
        self._clock_in(b)
        CrewLocation.objects.create(user=self.crew, lat=13.93, lng=121.61, accuracy_m=10)
        stale = CrewLocation.objects.create(user=self.other_crew, lat=13.9, lng=121.6)
        CrewLocation.objects.filter(pk=stale.pk).update(recorded_at=timezone.now() - datetime.timedelta(minutes=40))
        ancient = CrewLocation.objects.create(user=self.other_crew, lat=13.9, lng=121.6)
        CrewLocation.objects.filter(pk=ancient.pk).update(recorded_at=timezone.now() - datetime.timedelta(days=31))
        self.client.force_authenticate(self.office)
        r = self.client.get('/api/crew-location/live/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual([c['name'] for c in r.data['crew']], ['Jun'])        # the 40-min-old position isn't live
        self.assertEqual(r.data['crew'][0]['job']['id'], b.id)
        self.assertFalse(CrewLocation.objects.filter(pk=ancient.pk).exists())  # 30-day retention
        self.client.force_authenticate(self.crew)
        self.assertEqual(self.client.get('/api/crew-location/live/').status_code, 403)

    def test_arrival_is_checked_against_the_pin_and_tells_the_customer_once(self):
        from apps.library.models import Notification
        b = self._booking()
        self.client.force_authenticate(self.crew)
        url = '/api/crew-location/arrived/'
        far = self.client.post(url, {'kind': 'job', 'id': b.id, 'lat': 13.95, 'lng': 121.6129, 'accuracy': 10}, format='json')
        self.assertEqual(far.status_code, 400)                                 # ~1.6 km away
        self.assertGreater(far.data['distance_m'], 1000)
        at_gate = {'kind': 'job', 'id': b.id, 'lat': 13.9366, 'lng': 121.6129, 'accuracy': 15}   # ~90 m
        r = self.client.post(url, at_gate, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['notified'])
        self.assertFalse(self.client.post(url, at_gate, format='json').data['notified'])       # told once
        self.assertEqual(Notification.objects.filter(user=self.customer, kind='crew_arrived').count(), 1)
        self.client.force_authenticate(self.other_crew)
        self.assertEqual(self.client.post(url, at_gate, format='json').status_code, 404)        # not their job

    def test_rider_arrival_reminds_cod_customers_to_have_cash(self):
        from apps.library import addresses
        from apps.library.models import Notification, Order
        o = Order(customer_name='A', customer_email='c@example.com', total_price=500, payment_method='cod',
                  user=self.customer, delivery_crew=self.crew, status='Out for Delivery')
        addresses.apply_to_order(o, addresses.clean_address(QUEZON_ADDRESS))
        o.save()
        self.client.force_authenticate(self.crew)
        r = self.client.post('/api/crew-location/arrived/', {'kind': 'delivery', 'id': o.id, **self.here}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        note = Notification.objects.get(user=self.customer, kind='rider_arrived')
        self.assertIn('have the cash ready', note.message)


class StaffPhaseCTests(APITestCase):
    """Forgotten shifts (owner closes them; no live tracking, not "on shift"), and paged user accounts."""

    def setUp(self):
        from apps.library.models import StaffProfile
        self.owner = User.objects.create_superuser(username='owner', password='pw12345!', email='o@example.com')
        self.office = User.objects.create_user(username='office', password='pw12345!', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw12345!', first_name='Ana', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')

    def _shift(self, hours_ago):
        import datetime
        from django.utils import timezone
        from apps.library.models import Attendance
        return Attendance.objects.create(staff=self.crew, clock_in_time=timezone.now() - datetime.timedelta(hours=hours_ago))

    def test_owner_closes_a_forgotten_shift_with_the_real_end_time(self):
        import datetime
        from apps.library.models import ActivityLog
        old = self._shift(40)                     # clocked in two days ago, never out
        self.client.force_authenticate(self.owner)
        listed = self.client.get('/api/attendance/', {'forgotten': '1'}).data
        self.assertEqual([s['id'] for s in listed], [old.id])
        url = f'/api/attendance/{old.id}/close_shift/'
        too_long = (old.clock_in_time + datetime.timedelta(hours=20)).isoformat()
        self.assertIn('at most 16 hours', self.client.post(url, {'clock_out_time': too_long}, format='json').data['error'])
        before = (old.clock_in_time - datetime.timedelta(hours=1)).isoformat()
        self.assertEqual(self.client.post(url, {'clock_out_time': before}, format='json').status_code, 400)
        end = (old.clock_in_time + datetime.timedelta(hours=8, minutes=30)).isoformat()
        r = self.client.post(url, {'clock_out_time': end, 'note': 'Left the site at 4:30'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['total_hours'], 8.5)
        self.assertEqual((r.data['closed_by_name'], r.data['close_note']), ('owner', 'Left the site at 4:30'))
        self.assertTrue(ActivityLog.objects.filter(action='shift_closed').exists())
        self.assertEqual(self.client.post(url, {'clock_out_time': end}, format='json').status_code, 400)  # already closed
        self.assertEqual(self.client.get('/api/attendance/', {'forgotten': '1'}).data, [])
        other = self._shift(30)
        self.client.force_authenticate(self.office)
        self.assertIn(self.client.post(f'/api/attendance/{other.id}/close_shift/', {'clock_out_time': end}, format='json').status_code,
                      (403, 404))                                          # owner only

    def test_overview_flags_forgotten_shifts_for_the_owner_only(self):
        self._shift(30)                           # forgotten
        self.client.force_authenticate(self.owner)
        data = self.client.get('/api/admin/overview/').data
        keys = [a['key'] for a in data['attention']]
        self.assertIn('open_shifts', keys)
        self.assertEqual(data['today']['crew_on_shift'], 0)   # a forgotten shift isn't someone working now
        self._shift(2)                            # a real shift today
        self.assertEqual(self.client.get('/api/admin/overview/').data['today']['crew_on_shift'], 1)
        self.client.force_authenticate(self.office)
        self.assertNotIn('open_shifts', [a['key'] for a in self.client.get('/api/admin/overview/').data['attention']])

    def test_a_forgotten_shift_does_not_keep_live_tracking_on(self):
        self._shift(30)
        self.client.force_authenticate(self.crew)
        self.assertEqual(self.client.post('/api/crew-location/', {'lat': 13.93, 'lng': 121.61}, format='json').status_code, 409)
        self._shift(1)
        self.assertEqual(self.client.post('/api/crew-location/', {'lat': 13.93, 'lng': 121.61}, format='json').status_code, 201)

    def test_user_accounts_are_paged_on_the_server(self):
        for i in range(35):
            User.objects.create_user(username=f'buyer{i:02d}', password='pw12345!', email=f'b{i}@example.com')
        self.client.force_authenticate(self.owner)
        staff = self.client.get('/api/users/', {'page': 1}).data
        self.assertEqual(staff['group'], 'staff')
        self.assertEqual(staff['counts'], {'staff': 3, 'customers': 35, 'all': 38, 'closed': 0})
        self.assertEqual(len(staff['results']), 3)
        first = self.client.get('/api/users/', {'page': 1, 'group': 'customers'}).data
        self.assertEqual((len(first['results']), first['has_more']), (30, True))
        second = self.client.get('/api/users/', {'page': 2, 'group': 'customers'}).data
        self.assertEqual((len(second['results']), second['has_more']), (5, False))
        found = self.client.get('/api/users/', {'page': 1, 'group': 'all', 'q': 'buyer07'}).data
        self.assertEqual(([u['username'] for u in found['results']], found['counts']['all']), (['buyer07'], 1))
        self.assertEqual(len(self.client.get('/api/users/').data), 38)        # the plain list still works


class SettingOutTests(APITestCase):
    """setting_out.py: labels and tape measurements the crew sets the garden out with."""

    def setUp(self):
        from apps.library.models import GardenDesign, InventoryItem, ServiceBooking, StaffProfile
        self.palm = InventoryItem.objects.create(name='Christmas Palm', category='plant', unit_price=500, stock_quantity=9)
        self.bench = InventoryItem.objects.create(name='Garden Bench', category='furniture', unit_price=4000, stock_quantity=2)
        self.customer = User.objects.create_user(username='socust', password='pw')
        self.crew = User.objects.create_user(username='socrew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        # 8 m wide, 12 m deep. Mixed formats: an office Studio edit leaves Studio items next to AI ones.
        self.design = GardenDesign.objects.create(
            user=self.customer, name='Mixed', dimensions={'width': 8, 'length': 12},
            plant_breakdown=[{'plant_id': str(self.bench.id), 'name': 'Garden Bench', 'quantity': 1},
                             {'plant_id': str(self.palm.id), 'name': 'Christmas Palm', 'quantity': 2}],
            placed_items=[
                {'plant_id': str(self.palm.id), 'x': 1.0, 'z': 2.0},                  # back left
                {'product_id': self.palm.id, 'position': {'x': 2.5, 'y': 0, 'z': 4.5}},  # = lot (6.5, 10.5)
                {'plant_id': str(self.bench.id), 'x': 4.0, 'z': 11.0},
                {'is_existing': True, 'x': 7.0, 'z': 1.0},
            ])
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='Softscape',
                                                     scheduled_date='2027-03-01', status='Preparing', design=self.design)
        self.booking.assigned_crew.add(self.crew)

    def test_labels_follow_the_plant_list_and_measure_from_house_and_nearer_side(self):
        from apps.library.setting_out import setting_out
        so = setting_out(self.design)
        self.assertEqual([(t['no'], t['name'], t['quantity']) for t in so['types']],
                         [(1, 'Garden Bench', 1), (2, 'Christmas Palm', 2)])
        rows = {r['label']: r for r in so['items']}
        self.assertEqual(set(rows), {'1.1', '2.1', '2.2', 'E1'})
        # 2.1 is the palm nearest the house: the Studio one at lot (6.5, 10.5)
        self.assertEqual((rows['2.1']['from_house'], rows['2.1']['side'], rows['2.1']['from_side']), (1.5, 'right', 1.5))
        self.assertEqual((rows['2.2']['from_house'], rows['2.2']['side'], rows['2.2']['from_side']), (10.0, 'left', 1.0))
        self.assertEqual((rows['1.1']['from_house'], rows['1.1']['from_side']), (1.0, 4.0))
        self.assertTrue(rows['E1']['existing'])
        self.assertEqual((rows['E1']['from_house'], rows['E1']['side'], rows['E1']['from_side']), (11.0, 'right', 1.0))
        self.assertFalse(any(r['outside'] for r in so['items']))

    def test_crew_get_it_with_the_job_and_the_work_order_has_the_plan(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.crew).access_token}')
        data = self.client.get(f'/api/bookings/{self.booking.id}/').data
        self.assertEqual(len(data['design_details']['setting_out']['items']), 4)
        r = self.client.get(f'/api/bookings/{self.booking.id}/generate_pdf/')
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        pdf = b''.join(r.streaming_content) if getattr(r, 'streaming', False) else r.content
        self.assertTrue(pdf.startswith(b'%PDF'))

    def test_a_pool_and_its_pump_are_on_the_plan_as_already_on_site(self):
        from apps.library.setting_out import setting_out
        self.design.dimensions = {'width': 8, 'length': 12, 'siteSurvey': {'items': [
            {'kind': 'pool', 'x0': 2, 'z0': 3, 'x1': 5, 'z1': 8, 'shape': 'round', 'deck': 1.2},
            {'kind': 'pump', 'x': 7.5, 'z': 5},
            {'kind': 'clear', 'x0': 0, 'z0': 0, 'x1': 1, 'z1': 1}]}}   # a plain keep-clear area isn't listed
        self.design.save(update_fields=['dimensions'])
        so = setting_out(self.design)
        rows = {r['label']: r for r in so['items']}
        self.assertEqual(set(rows), {'1.1', '2.1', '2.2', 'E1', 'E2', 'E3'})   # from the house out: pool, pump, kept tree
        pool, pump = rows['E1'], rows['E2']
        self.assertEqual((pool['from_house'], pool['side'], pool['from_side']), (4.0, 'left', 2.0))   # to the water's edge
        self.assertEqual(pool['area'], {'kind': 'pool', 'x0': 2.0, 'z0': 3.0, 'x1': 5.0, 'z1': 8.0, 'shape': 'round', 'deck': 1.2})
        self.assertIn('keep the 1.2 m deck clear', pool['name'])
        self.assertEqual((pump['from_house'], pump['side'], pump['from_side']), (7.0, 'right', 0.5))
        self.assertEqual(pump['area'], {'kind': 'pump', 'x0': 7.0, 'z0': 4.5, 'x1': 8.0, 'z1': 5.5})
        self.assertTrue(pool['existing'] and pump['existing'])
        self.assertEqual(rows['E3']['name'], 'Already on site: keep')
        # The work order draws them
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.crew).access_token}')
        r = self.client.get(f'/api/bookings/{self.booking.id}/generate_pdf/')
        self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_design_without_items_has_no_plan(self):
        from apps.library.models import GardenDesign
        from apps.library.setting_out import setting_out
        self.assertIsNone(setting_out(GardenDesign(dimensions={'width': 5, 'length': 5}, placed_items=[])))
        self.assertIsNone(setting_out(None))

    def test_work_order_prints_an_approved_design(self):
        from apps.library import design_review
        office = User.objects.create_user(username="sooffice", password="pw", is_staff=True)
        design_review.approve_in_person(self.booking, office, "Signed at the site visit")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(self.crew).access_token}")
        r = self.client.get(f"/api/bookings/{self.booking.id}/generate_pdf/")
        self.assertEqual(r.status_code, status.HTTP_200_OK)


class CrewSyncStatusTests(APITestCase):
    """Crew phones report their offline outbox (counts only); the office sees who has unsent work."""

    def setUp(self):
        from apps.library.models import StaffProfile
        self.crew = User.objects.create_user(username='syncrew', password='pw', first_name='Jun', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.crew2 = User.objects.create_user(username='syncrew2', password='pw', first_name='Ana', is_staff=True)
        StaffProfile.objects.create(user=self.crew2, role='FIELD_CREW')
        self.office = User.objects.create_superuser(username='syncboss', password='pw', email='b@example.com')
        self.customer = User.objects.create_user(username='synccust', password='pw')

    def _rows(self):
        self.client.force_authenticate(self.office)
        r = self.client.get('/api/crew-sync/')
        self.assertEqual(r.status_code, 200, r.data)
        return {row['user_id']: row for row in r.data['crew']}

    def test_phone_report_is_kept_and_unsent_work_comes_first(self):
        from django.utils import timezone
        self.client.force_authenticate(self.crew2)
        self.assertEqual(self.client.post('/api/crew-sync/', {'waiting': 0, 'failed': 0}, format='json').status_code, 200)
        self.client.force_authenticate(self.crew)
        oldest = (timezone.now() - timezone.timedelta(hours=3)).isoformat()
        self.assertEqual(self.client.post('/api/crew-sync/', {'waiting': 4, 'failed': 0, 'oldest_waiting_at': oldest},
                                          format='json').status_code, 200)
        self.client.force_authenticate(self.office)
        crew = self.client.get('/api/crew-sync/').data['crew']
        self.assertEqual([c['user_id'] for c in crew], [self.crew.id, self.crew2.id])   # unsent first
        self.assertEqual((crew[0]['state'], crew[0]['waiting']), ('unsent', 4))
        self.assertIsNotNone(crew[0]['oldest_waiting_at'])
        self.assertEqual(crew[1]['state'], 'ok')

    def test_refused_and_never_reported(self):
        self.client.force_authenticate(self.crew)
        self.client.post('/api/crew-sync/', {'waiting': 1, 'failed': 2}, format='json')
        rows = self._rows()
        self.assertEqual(rows[self.crew.id]['state'], 'refused')
        self.assertEqual(rows[self.crew2.id]['state'], 'never')

    def test_bad_values_are_cleaned(self):
        from django.utils import timezone
        self.client.force_authenticate(self.crew)
        future = (timezone.now() + timezone.timedelta(days=2)).isoformat()
        self.client.post('/api/crew-sync/', {'waiting': '-3', 'failed': 'x', 'oldest_waiting_at': future}, format='json')
        row = self._rows()[self.crew.id]
        self.assertEqual((row['waiting'], row['failed'], row['oldest_waiting_at']), (0, 0, None))
        self.client.force_authenticate(self.crew)
        self.client.post('/api/crew-sync/', {'waiting': 99999, 'oldest_waiting_at': future}, format='json')
        row = self._rows()[self.crew.id]
        self.assertEqual(row['waiting'], 500)
        self.assertLessEqual(row['oldest_waiting_at'], timezone.now())   # a fast phone clock can't set the future

    def test_quiet_while_on_a_job(self):
        from django.utils import timezone
        from apps.library.models import Attendance, StaffProfile
        Attendance.objects.create(staff=self.crew, clock_in_time=timezone.now() - timezone.timedelta(hours=3))
        StaffProfile.objects.filter(user=self.crew).update(sync_at=timezone.now() - timezone.timedelta(minutes=90))
        row = self._rows()[self.crew.id]
        self.assertEqual((row['state'], row['on_shift']), ('quiet', True))

    def test_only_crew_report_and_only_office_reads(self):
        for user in (self.customer, self.office):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.post('/api/crew-sync/', {'waiting': 1}, format='json').status_code, 403)
        for user in (self.customer, self.crew):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get('/api/crew-sync/').status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get('/api/crew-sync/').status_code, 401)


class CrewSchedulingTests(APITestCase):
    """Panel revisions 2, 3 and 8 (phase S1): crew days off, declining a job, and assigning only crew who can come
    (crew_schedule.py). Days are picked a week or more ahead, on Wednesdays, so no rest day gets in the way."""

    def setUp(self):
        import datetime
        from django.utils import timezone
        from apps.library.models import ServiceBooking, StaffProfile
        self.dt = datetime
        self.office = User.objects.create_user('office', 'office@example.com', 'pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.ana = User.objects.create_user('ana', 'ana@example.com', 'pw', is_staff=True, first_name='Ana')
        StaffProfile.objects.create(user=self.ana, role='FIELD_CREW')
        self.ben = User.objects.create_user('ben', 'ben@example.com', 'pw', is_staff=True, first_name='Ben')
        StaffProfile.objects.create(user=self.ben, role='FIELD_CREW')
        self.customer = User.objects.create_user('cust', 'c@example.com', 'pw')
        self.today = timezone.localdate()
        d = self.today + datetime.timedelta(days=7)
        self.wed = d + datetime.timedelta(days=(2 - d.weekday()) % 7)
        self.job = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Preparing',
                                                 scheduled_date=self.wed)
        self.job.assigned_crew.add(self.ana)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _day(self, n):
        return self.wed + self.dt.timedelta(days=n)

    def _off(self, user, start, end=None, kind='day_off', by=None, **extra):
        self._as(by or user)
        body = {'start': str(start), 'end': str(end or start), 'kind': kind, **extra}
        if by:
            body['crew'] = user.id
        return self.client.post('/api/crew-time-off/', body, format='json')

    def _booking(self, day, crew=(), end=None):
        from apps.library.models import ProjectTracker, ServiceBooking
        b = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Preparing', scheduled_date=day)
        b.assigned_crew.set(crew)
        if end:
            ProjectTracker.objects.create(booking=b, estimated_end_date=end)
        return b

    def _notes(self, user, kind):
        from apps.library.models import Notification
        return list(Notification.objects.filter(user=user, kind=kind))

    def test_each_day_has_one_state(self):
        from apps.library.models import CrewTimeOff
        self._booking(self._day(1), [self.ben], end=self._day(3))        # a 3-day job: Thu–Sat
        # The office keeps her on the job (say a half day): the day is still "off", with the job listed
        self.assertEqual(self._off(self.ana, self.wed, kind='sick', by=self.office, remove_from_jobs=False).status_code, 201)
        cancelled = self._off(self.ben, self._day(7)).data['id']
        CrewTimeOff.objects.filter(pk=cancelled).update(cancelled_at=self.dt.datetime(2030, 1, 1, tzinfo=self.dt.timezone.utc))
        self._as(self.office)
        data = self.client.get('/api/bookings/schedule/', {'from': str(self.wed), 'to': str(self._day(7))}).data
        ana, ben = data['days'][str(self.ana.id)], data['days'][str(self.ben.id)]
        cell = ana[str(self.wed)]
        self.assertEqual((cell['state'], cell['kind'], cell['jobs']), ('off', 'sick', [self.job.id]))   # off beats busy
        self.assertEqual([ben[str(self._day(n))]['state'] for n in (1, 2, 3)], ['busy', 'busy', 'busy'])
        self.assertEqual(ben[str(self._day(4))]['state'], 'rest')                                       # Sunday
        self.assertNotIn(str(self._day(7)), ben)                                                          # cancelled: free
        self.assertNotIn(str(self._day(5)), ben)
        row = next(b for b in data['bookings'] if b['crew'] == [self.ben.id])
        self.assertEqual((row['date'], row['end']), (self._day(1), self._day(3)))
        # A job that started before the range still shows (it overlaps)
        data = self.client.get('/api/bookings/schedule/', {'from': str(self._day(2)), 'to': str(self._day(2))}).data
        self.assertEqual([b['crew'] for b in data['bookings']], [[self.ben.id]])

    def test_crew_mark_their_own_days_within_the_limits(self):
        r = self._off(self.ben, self._day(1), self._day(2), kind='leave', note='Family')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['crew'], r.data['label'], r.data['by_office']), (self.ben.id, f'On leave {self._day(1):%b} {self._day(1).day}–{self._day(2).day}', False))
        [note] = self._notes(self.office, 'crew_time_off')
        self.assertIn('Ben can’t work', note.message)
        self.assertEqual(self._off(self.ben, self._day(2)).status_code, 400)                     # already marked
        self.assertEqual(self._off(self.ben, self.today - self.dt.timedelta(days=1)).status_code, 400)
        self.assertEqual(self._off(self.ben, self.today + self.dt.timedelta(days=91)).status_code, 400)
        self.assertEqual(self._off(self.ben, self._day(10), self._day(40)).status_code, 400)      # 31 days
        self.assertEqual(self._off(self.ben, self.today, kind='sick').status_code, 201)          # sick today is fine
        self.assertEqual(self._off(self.ben, self._day(20), kind='other').status_code, 400)      # "other" needs a note
        self._as(self.ben)   # crew can't mark someone else
        r = self.client.post('/api/crew-time-off/', {'crew': self.ana.id, 'start': str(self._day(30)), 'kind': 'day_off'}, format='json')
        self.assertEqual(r.data['crew'], self.ben.id)
        self._as(self.ana)
        self.assertEqual(self.client.get('/api/crew-time-off/').data, [])
        self._as(self.customer)
        self.assertEqual(self.client.get('/api/crew-time-off/').status_code, 403)

    def test_crew_off_on_a_job_day_decline_it_after_confirming(self):
        from apps.library.models import JobDecline
        r = self._off(self.ana, self.wed, kind='sick')
        self.assertEqual(r.status_code, 409)
        self.assertEqual([c['id'] for c in r.data['conflicts']], [self.job.id])
        self.assertTrue(self.job.assigned_crew.filter(pk=self.ana.pk).exists())
        r = self._off(self.ana, self.wed, kind='sick', confirm_decline=True)
        self.assertEqual((r.status_code, r.data['declined']), (201, [self.job.id]))
        self.assertFalse(self.job.assigned_crew.exists())
        dec = JobDecline.objects.get(booking=self.job)
        self.assertEqual((dec.crew, dec.reason, dec.time_off_id), (self.ana, 'sick', r.data['id']))
        [note] = self._notes(self.office, 'crew_time_off')
        self.assertIn(f'#{self.job.id}', note.message)
        self.assertEqual(self._notes(self.office, 'job_declined'), [])   # one notice, not two
        self._as(self.office)
        self.assertGreaterEqual(self.client.get('/api/bookings/counts/').data['dispatch'], 1)   # back in Needs crew

    def test_the_office_marks_anyone_and_chooses_to_remove_or_keep(self):
        r = self._off(self.ana, self.wed, by=self.office)
        self.assertEqual(r.status_code, 409)
        r = self._off(self.ana, self.wed, by=self.office, remove_from_jobs=False)
        self.assertEqual((r.status_code, r.data['kept'], r.data['by_office']), (201, [self.job.id], True))
        self.assertTrue(self.job.assigned_crew.filter(pk=self.ana.pk).exists())
        self.assertEqual(len(self._notes(self.ana, 'time_off_set')), 1)
        job2 = self._booking(self._day(7), [self.ana])
        r = self._off(self.ana, self._day(7), by=self.office, remove_from_jobs=True)
        self.assertEqual(r.data['removed'], [job2.id])
        self.assertFalse(job2.assigned_crew.exists())
        self.assertTrue(any(f'booking #{job2.id}' in n.message for n in self._notes(self.ana, 'time_off_set')))

    def test_cancelling_days_off(self):
        entry = self._off(self.ben, self._day(1)).data['id']
        self._as(self.office)
        url = f'/api/crew-time-off/{entry}/cancel/'
        self.assertEqual(self.client.post(url, {}, format='json').status_code, 400)        # the office says why
        r = self.client.post(url, {'reason': 'Big install that day'}, format='json')
        self.assertIsNotNone(r.data['cancelled_at'])
        [note] = self._notes(self.ben, 'time_off_cancelled')
        self.assertIn('Big install that day', note.message)
        office_made = self._off(self.ben, self._day(5), by=self.office).data['id']
        self._as(self.ben)   # days the office marked are the office's to change
        self.assertEqual(self.client.post(f'/api/crew-time-off/{office_made}/cancel/', {}, format='json').status_code, 403)
        own = self._off(self.ben, self._day(2)).data['id']
        self._as(self.ana)
        self.assertEqual(self.client.post(f'/api/crew-time-off/{own}/cancel/', {}, format='json').status_code, 404)
        self._as(self.ben)
        self.assertEqual(self.client.post(f'/api/crew-time-off/{own}/cancel/', {}, format='json').status_code, 200)

    def test_declining_an_assigned_job(self):
        from django.utils import timezone
        from apps.library.models import Attendance, JobDecline
        url = f'/api/bookings/{self.job.id}/decline/'
        self._as(self.ana)
        self.assertEqual(self.client.post(url, {'reason': 'other'}, format='json').status_code, 400)   # say why
        self.assertEqual(self.client.post(url, {'reason': 'nope'}, format='json').status_code, 400)
        Attendance.objects.create(staff=self.ana, booking=self.job, clock_in_time=timezone.now())
        r = self.client.post(url, {'reason': 'transport'}, format='json')
        self.assertIn('clocked in', r.data['error'])
        Attendance.objects.all().update(clock_out_time=timezone.now())
        r = self.client.post(url, {'reason': 'transport', 'note': 'Motorbike broke down'}, format='json')
        self.assertEqual((r.status_code, r.data['late']), (200, False))
        self.assertFalse(self.job.assigned_crew.exists())
        [note] = self._notes(self.office, 'job_declined')
        self.assertIn('no transport or too far (Motorbike broke down)', note.message)
        self.assertIn('no crew now', note.message)
        self.assertEqual(self.client.post(url, {'reason': 'transport'}, format='json').status_code, 200)   # resent
        self.assertEqual(JobDecline.objects.count(), 1)
        self._as(self.ben)   # not on the job
        self.assertEqual(self.client.post(url, {'reason': 'transport'}, format='json').status_code, 400)
        self._as(self.office)
        self.assertEqual(self.client.post(url, {'reason': 'transport'}, format='json').status_code, 403)
        # Tomorrow's job: a late decline, which reaches phones too
        soon = self._booking(self.today + self.dt.timedelta(days=1), [self.ben])
        self._as(self.ben)
        self.assertTrue(self.client.post(f'/api/bookings/{soon.id}/decline/', {'reason': 'sick'}, format='json').data['late'])
        done = self._booking(self._day(1), [self.ben])
        done.status = 'Finished'
        done.save()
        self.assertEqual(self.client.post(f'/api/bookings/{done.id}/decline/', {'reason': 'sick'}, format='json').status_code, 400)

    def test_assigning_checks_who_can_come(self):
        from apps.library.models import ActivityLog
        self._off(self.ben, self.wed, kind='sick')
        url = f'/api/bookings/{self.job.id}/assign_crew/'
        self._as(self.office)
        r = self.client.post(url, {'crew_ids': [self.ana.id, self.ben.id]}, format='json')
        self.assertEqual(r.status_code, 409)
        self.assertEqual([(u['id'], u['state']) for u in r.data['unavailable']], [(self.ben.id, 'off')])
        self.assertFalse(self.job.assigned_crew.filter(pk=self.ben.pk).exists())
        r = self.client.post(url, {'crew_ids': [self.ana.id, self.ben.id], 'override_reason': 'Half day only'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(ActivityLog.objects.filter(action='crew_override', summary__contains='Half day only').exists())
        # Editing a crew never re-checks people already on it
        self.assertEqual(self.client.post(url, {'crew_ids': [self.ben.id]}, format='json').status_code, 200)
        # Busy elsewhere that day: saved, with a warning
        other = self._booking(self.wed, [self.ana])
        r = self.client.post(f'/api/bookings/{other.id}/assign_crew/', {'crew_ids': [self.ana.id, self.ben.id]}, format='json')
        self.assertEqual(r.status_code, 409)   # Ben is still off
        third = self._booking(self._day(1))
        self._booking(self._day(1), [self.ana])
        r = self.client.post(f'/api/bookings/{third.id}/assign_crew/', {'crew_ids': [self.ana.id]}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['warnings'], ['Ana: 1 other job that day'])

    def test_someone_who_declined_is_not_offered_again_without_a_reason(self):
        self._as(self.ana)
        self.client.post(f'/api/bookings/{self.job.id}/decline/', {'reason': 'tools'}, format='json')
        self._as(self.office)
        opts = {r['id']: r for r in self.client.get(f'/api/bookings/{self.job.id}/crew-options/').data['crew']}
        self.assertEqual((opts[self.ana.id]['group'], opts[self.ana.id]['state']), ('unavailable', 'declined'))
        self.assertIn('lacking tools or skills', opts[self.ana.id]['reason'])
        self.assertEqual(opts[self.ben.id]['group'], 'available')
        url = f'/api/bookings/{self.job.id}/assign_crew/'
        self.assertEqual(self.client.post(url, {'crew_ids': [self.ana.id]}, format='json').status_code, 409)
        self.assertEqual(self.client.post(url, {'crew_ids': [self.ben.id]}, format='json').status_code, 200)
        from apps.library.models import JobDecline
        self.assertIsNotNone(JobDecline.objects.get().reassigned_at)

    def test_crew_options_cover_every_day_of_the_job(self):
        from apps.library.models import ProjectTracker
        ProjectTracker.objects.create(booking=self.job, estimated_end_date=self._day(2))
        self._booking(self._day(2), [self.ben])
        self._as(self.office)
        data = self.client.get(f'/api/bookings/{self.job.id}/crew-options/').data
        self.assertEqual((data['start'], data['end']), (self.wed, self._day(2)))
        ben = next(r for r in data['crew'] if r['id'] == self.ben.id)
        self.assertEqual((ben['group'], ben['reason']), ('warn', '1 other job on 1 of the 3 days'))
        ana = next(r for r in data['crew'] if r['id'] == self.ana.id)
        self.assertEqual((ana['group'], ana['assigned']), ('available', True))
        self._as(self.ana)
        self.assertEqual(self.client.get(f'/api/bookings/{self.job.id}/crew-options/').status_code, 403)

    def test_reschedule_names_crew_who_are_off_that_day(self):
        self._off(self.ana, self._day(7), kind='leave')
        self._as(self.office)
        r = self.client.post(f'/api/bookings/{self.job.id}/reschedule/',
                             {'scheduled_date': str(self._day(7)), 'reason': 'Rain'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['crew_busy'], [])
        self.assertEqual([(c['id'], c['reason'][:8]) for c in r.data['crew_unavailable']], [(self.ana.id, 'On leave')])

    def test_work_days_set_by_the_office(self):
        self._as(self.ana)
        self.assertEqual(self.client.post('/api/crew-time-off/work-days/', {'crew': self.ana.id, 'work_days': [0]},
                                          format='json').status_code, 403)
        self._as(self.office)
        url = '/api/crew-time-off/work-days/'
        self.assertEqual(self.client.post(url, {'crew': self.ben.id, 'work_days': []}, format='json').status_code, 400)
        r = self.client.post(url, {'crew': self.ben.id, 'work_days': [0, 1, 3, 4]}, format='json')   # not Wednesdays
        self.assertEqual(r.data['work_days'], [0, 1, 3, 4])
        r = self.client.post(f'/api/bookings/{self.job.id}/assign_crew/', {'crew_ids': [self.ana.id, self.ben.id]}, format='json')
        self.assertEqual((r.status_code, r.data['warnings']), (200, ['Ben: Rest day']))


    # ── Half days (CrewTimeOff.part): the morning visits or the afternoon ones ──

    def _at(self, day, time, crew=(), end=None):
        b = self._booking(day, crew, end=end)
        b.preferred_time = time
        b.save(update_fields=['preferred_time'])
        return b

    def _options(self, booking):
        self._as(self.office)
        return {r['id']: r for r in self.client.get(f'/api/bookings/{booking.id}/crew-options/').data['crew']}

    def test_a_job_has_a_half_from_its_time(self):
        from apps.library.crew_schedule import booking_part
        from apps.library.models import ServiceBooking
        for time, part in [('morning', 'am'), ('afternoon', 'pm'), ('anytime', ''), ('', ''),
                           ('8:00 AM - 10:00 AM', 'am'), ('10:00 AM - 12:00 PM', 'am'), ('1:00 PM - 3:00 PM', 'pm'),
                           ('12:00 PM', 'pm'), ('after lunch', '')]:
            self.assertEqual(booking_part(ServiceBooking(preferred_time=time)), part, time)

    def test_a_half_day_is_one_date_and_the_two_halves_can_both_be_off(self):
        r = self._off(self.ben, self._day(1), self._day(2), part='am')
        self.assertEqual(r.status_code, 400)
        self.assertIn('one date', r.data['error'])
        self.assertEqual(self._off(self.ben, self._day(1), part='noon').status_code, 400)
        r = self._off(self.ben, self._day(1), part='am', kind='other', note='Clinic')
        self.assertEqual((r.status_code, r.data['part'], r.data['part_label']), (201, 'am', 'Morning'))
        self.assertEqual(r.data['label'], f'Unavailable {self._day(1):%a %b} {self._day(1).day} (morning)')
        self.assertEqual(self._off(self.ben, self._day(1), part='am').status_code, 400)      # the same half again
        self.assertEqual(self._off(self.ben, self._day(1)).status_code, 400)                 # the whole day over it
        self.assertEqual(self._off(self.ben, self._day(1), part='pm').status_code, 201)      # the other half
        self._as(self.office)
        cell = self.client.get('/api/bookings/schedule/', {'from': str(self._day(1)), 'to': str(self._day(1))}
                               ).data['days'][str(self.ben.id)][str(self._day(1))]
        self.assertEqual((cell['state'], cell['part']), ('off', ''))                        # both halves: the whole day
        self.assertIn('(morning)', cell['label'])
        self.assertIn('(afternoon)', cell['label'])
        self.assertEqual(self._off(self.ana, self._day(2), part='am').status_code, 201)
        self.assertEqual(self._off(self.ana, self._day(2), self._day(3)).status_code, 400)   # a whole day over a half

    def test_a_half_day_declines_only_that_halfs_jobs(self):
        from apps.library.models import JobDecline
        afternoon = self._at(self._day(1), 'afternoon', [self.ana])
        morning = self._at(self._day(1), '8:00 AM - 10:00 AM', [self.ana])
        r = self._off(self.ana, self._day(1), part='am', kind='sick')
        self.assertEqual((r.status_code, [c['id'] for c in r.data['conflicts']]), (409, [morning.id]))
        self.assertIn('that morning', r.data['error'])
        r = self._off(self.ana, self._day(1), part='am', kind='sick', confirm_decline=True)
        self.assertEqual((r.status_code, r.data['declined'], r.data['heads_up']), (201, [morning.id], []))
        self.assertTrue(afternoon.assigned_crew.filter(pk=self.ana.pk).exists())
        self.assertEqual(list(JobDecline.objects.values_list('booking_id', flat=True)), [morning.id])

    def test_an_any_time_job_on_a_half_day_is_a_heads_up_not_a_decline(self):
        # self.job is Wednesday, any time, with Ana on it
        r = self._off(self.ana, self.wed, part='pm')
        self.assertEqual((r.status_code, r.data['declined'], [j['id'] for j in r.data['heads_up']]), (201, [], [self.job.id]))
        self.assertTrue(self.job.assigned_crew.filter(pk=self.ana.pk).exists())
        [note] = self._notes(self.office, 'crew_time_off')
        self.assertIn(f'Still on #{self.job.id} that day: set it for the morning', note.message)
        # The office sees why she is only a warning on it, and which half to book
        ana = self._options(self.job)[self.ana.id]
        self.assertEqual((ana['state'], ana['group']), ('part', 'warn'))
        self.assertEqual(ana['reason'], f'Afternoon off {self.wed:%a %b} {self.wed.day}: book this visit for the morning')

    def test_assigning_on_a_half_day_blocks_only_that_half(self):
        self.assertEqual(self._off(self.ben, self.wed, part='am').status_code, 201)
        morning = self._at(self.wed, 'morning')
        afternoon = self._at(self.wed, '1:00 PM - 3:00 PM')
        longer = self._at(self._day(-1), 'morning', end=self._day(1))                  # Tue–Thu
        self.assertEqual(self._options(morning)[self.ben.id]['state'], 'off')
        r = self.client.post(f'/api/bookings/{morning.id}/assign_crew/', {'crew_ids': [self.ben.id]}, format='json')
        self.assertEqual((r.status_code, r.data['unavailable'][0]['id']), (409, self.ben.id))
        ben = self._options(afternoon)[self.ben.id]
        self.assertEqual((ben['state'], ben['reason']),
                         ('part', f'Morning off {self.wed:%a %b} {self.wed.day}: this visit is in the afternoon'))
        r = self.client.post(f'/api/bookings/{afternoon.id}/assign_crew/', {'crew_ids': [self.ben.id]}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data['warnings']), 1)
        self.assertIn('this visit is in the afternoon', r.data['warnings'][0])
        # Several days: a warning, and the afternoon job he now has that Wednesday is counted too
        self.assertEqual(self._options(longer)[self.ben.id]['reason'],
                         f'Morning off {self.wed:%a %b} {self.wed.day}: they miss part of this job; also 1 other job')

    def test_moving_a_job_into_their_half_day_off_says_so(self):
        job = self._at(self.wed, 'morning', [self.ben])
        self.assertEqual(self._off(self.ben, self.wed, part='pm').status_code, 201)
        self._as(self.office)
        r = self.client.post(f'/api/bookings/{job.id}/reschedule/',
                             {'scheduled_date': str(self.wed), 'preferred_time': 'afternoon', 'reason': 'Customer asked'},
                             format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([c['id'] for c in r.data['crew_unavailable']], [self.ben.id])
        self.assertIn('(afternoon)', r.data['crew_unavailable'][0]['reason'])


class CrewCapacityTests(APITestCase):
    """Scheduling phase S2: a job's crew-hours are split across its crew and its working days; a person's day is
    full at the rate card's productive hours (6.5 by default), and assigning more says by how much (crew_schedule.py)."""

    def setUp(self):
        import datetime
        from django.utils import timezone
        from apps.library.models import StaffProfile
        self.dt = datetime
        self.office = User.objects.create_user('office', 'o@example.com', 'pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.ana = User.objects.create_user('ana', 'a@example.com', 'pw', is_staff=True, first_name='Ana')
        StaffProfile.objects.create(user=self.ana, role='FIELD_CREW')
        self.ben = User.objects.create_user('ben', 'b@example.com', 'pw', is_staff=True, first_name='Ben')
        StaffProfile.objects.create(user=self.ben, role='FIELD_CREW')
        self.customer = User.objects.create_user('cust', 'c@example.com', 'pw')
        d = timezone.localdate() + datetime.timedelta(days=7)
        self.wed = d + datetime.timedelta(days=(2 - d.weekday()) % 7)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.office).access_token}')

    def _day(self, n):
        return self.wed + self.dt.timedelta(days=n)

    def _job(self, day, crew, hours=None, end=None, design_hours=None):
        """A booking with a work estimate of `hours` crew-hours (an office end date, so nothing re-estimates it)."""
        from apps.library.models import GardenDesign, ProjectTracker, ServiceBooking
        design = GardenDesign.objects.create(name='D', user=self.customer,
                                             cost_estimate={'work': {'low': design_hours * 10}}) if design_hours else None
        b = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Preparing',
                                          scheduled_date=day, design=design)
        b.assigned_crew.set(crew)
        if hours is not None:
            ProjectTracker.objects.create(booking=b, estimated_end_date=end or day, end_date_source='office',
                                          work_estimate={'crew_hours': hours, 'crew_count': len(crew), 'low': 1, 'high': 1})
        return b

    def _schedule(self, start, end):
        return self.client.get('/api/bookings/schedule/', {'from': str(start), 'to': str(end)}).data

    def test_hours_are_split_across_the_crew_and_the_working_days(self):
        self._job(self.wed, [self.ana, self.ben], hours=39, end=self._day(2))      # Wed–Fri: 39 / 2 / 3 = 6.5 each
        self._job(self._day(3), [self.ben], hours=8, end=self._day(5))              # Sat–Mon, Sunday off: 4 + 4
        data = self._schedule(self.wed, self._day(5))
        self.assertEqual(data['capacity'], 6.5)
        ana, ben = data['days'][str(self.ana.id)], data['days'][str(self.ben.id)]
        self.assertEqual([(ana[str(self._day(n))]['state'], ana[str(self._day(n))]['hours']) for n in range(3)],
                         [('full', 6.5)] * 3)
        self.assertEqual((ben[str(self._day(3))]['state'], ben[str(self._day(3))]['hours']), ('busy', 4.0))
        self.assertEqual(ben[str(self._day(4))]['hours'], 0.0)                     # Sunday: on the job, no work counted
        self.assertEqual(ben[str(self._day(5))]['hours'], 4.0)

    def test_assigning_onto_a_full_day_says_by_how_much(self):
        self._job(self.wed, [self.ana], hours=4)
        new = self._job(self.wed, [], design_hours=5)                                # 5 crew-hours, one day
        opts = {r['id']: r for r in self.client.get(f'/api/bookings/{new.id}/crew-options/').data['crew']}
        self.assertEqual((opts[self.ana.id]['state'], opts[self.ana.id]['group']), ('full', 'warn'))
        self.assertEqual(opts[self.ana.id]['reason'], 'Would be 9.0 h of 6.5 h: 1 other job')
        self.assertEqual(opts[self.ben.id]['state'], 'free')
        r = self.client.post(f'/api/bookings/{new.id}/assign_crew/', {'crew_ids': [self.ana.id]}, format='json')
        self.assertEqual(r.status_code, 200)                                         # a warning, never a block
        self.assertEqual(r.data['warnings'], ['Ana: Would be 9.0 h of 6.5 h: 1 other job'])
        # Ben joining Ana on it would do 2.5 h of it, with nothing else that day
        opts = {r['id']: r for r in self.client.get(f'/api/bookings/{new.id}/crew-options/').data['crew']}
        self.assertEqual(opts[self.ben.id]['state'], 'free')

    def test_room_left_is_busy_with_the_hours(self):
        self._job(self.wed, [self.ana], hours=2)
        new = self._job(self.wed, [], design_hours=3)
        ana = next(r for r in self.client.get(f'/api/bookings/{new.id}/crew-options/').data['crew'] if r['id'] == self.ana.id)
        self.assertEqual((ana['state'], ana['reason']), ('busy', '1 other job that day (2 h)'))

    def test_an_already_full_day_is_full_even_without_an_estimate_for_the_new_job(self):
        self._job(self.wed, [self.ana], hours=7)
        new = self._job(self.wed, [])
        ana = next(r for r in self.client.get(f'/api/bookings/{new.id}/crew-options/').data['crew'] if r['id'] == self.ana.id)
        self.assertEqual((ana['state'], ana['reason']), ('full', 'Fully booked (7 h of 6.5 h)'))

    def test_jobs_without_an_estimate_are_busy_without_hours(self):
        self._job(self.wed, [self.ana])
        cell = self._schedule(self.wed, self.wed)['days'][str(self.ana.id)][str(self.wed)]
        self.assertEqual((cell['state'], cell['hours']), ('busy', 0.0))

    def test_a_half_day_off_gives_half_the_hours(self):
        from apps.library.models import CrewTimeOff
        CrewTimeOff.objects.create(crew=self.ana, start=self.wed, end=self.wed, part='pm', created_by=self.ana)
        new = self._job(self.wed, [], design_hours=4)                                # 4 crew-hours, any time
        opts = {r['id']: r for r in self.client.get(f'/api/bookings/{new.id}/crew-options/').data['crew']}
        self.assertEqual(opts[self.ana.id]['state'], 'full')
        self.assertEqual(opts[self.ana.id]['reason'],
                         f'Would be 4.0 h of 3.25 h: Day off {self.wed:%a %b} {self.wed.day} (afternoon)')
        small = self._job(self.wed, [], design_hours=3)
        opts = {r['id']: r for r in self.client.get(f'/api/bookings/{small.id}/crew-options/').data['crew']}
        self.assertEqual(opts[self.ana.id]['state'], 'part')
