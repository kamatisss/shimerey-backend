"""Projects: workflow to sign-off, photos and portfolio, the board, finish dates and project length."""
from datetime import timedelta
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
import shutil
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from apps.library.models import InventoryItem
from .helpers import QUEZON_ADDRESS, TEMP_MEDIA, _photo_with_gps, finish_crew_work


class ProjectWorkflowTests(APITestCase):
    """Booking → crew → sign-off → billing workflow."""

    SITE = (14.5995, 120.9842)  # Manila

    def setUp(self):
        from apps.library.models import StaffProfile, ServiceBooking, ProjectTracker, GardenDesign
        self.ServiceBooking, self.ProjectTracker = ServiceBooking, ProjectTracker
        self.admin = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.admin, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.other_crew = User.objects.create_user(username='crew2', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.other_crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw')

        self.design = GardenDesign.objects.create(name='D', total_cost=40000, user=self.customer)
        self.booking = ServiceBooking.objects.create(
            user=self.customer, service_type='Softscape', scheduled_date='2026-11-01',
            status='Installing', design=self.design, site_lat=self.SITE[0], site_lng=self.SITE[1],
        )
        self.booking.assigned_crew.add(self.crew)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _status(self, status_value):
        return self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': status_value}, format='json')

    # ── sign-off ────────────────────────────────────────────────────────────
    def test_crew_cannot_finish_directly(self):
        self._as(self.crew)
        self.assertEqual(self._status('Finished').status_code, status.HTTP_403_FORBIDDEN)

    def test_crew_submits_for_review_and_admins_are_notified(self):
        from apps.library.models import Notification
        finish_crew_work(self.booking)
        self._as(self.crew)
        self.assertEqual(self._status('For Review').status_code, status.HTTP_200_OK)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, 'For Review')
        self.assertTrue(Notification.objects.filter(user=self.admin, message__contains='awaiting your sign-off').exists())
        self.assertFalse(Notification.objects.filter(user=self.crew).exists())

    def test_unassigned_crew_cannot_touch_booking(self):
        self._as(self.other_crew)
        self.assertEqual(self._status('For Review').status_code, status.HTTP_404_NOT_FOUND)

    def test_admin_sign_off_completes_tracker(self):
        self.booking.status = 'For Review'
        self.booking.save()
        self._as(self.admin)
        self.assertEqual(self._status('Finished').status_code, status.HTTP_200_OK)
        tracker = self.ProjectTracker.objects.get(booking=self.booking)  # created for this legacy booking
        self.assertEqual(tracker.status, 'COMPLETED')
        self.assertEqual(tracker.total_price, 40000)
        self.assertTrue(tracker.history_logs.filter(remarks__contains='Signed off').exists())

    # ── project tracker / billing ───────────────────────────────────────────
    def test_new_booking_gets_tracker_priced_from_design(self):
        self._as(self.customer)
        response = self.client.post('/api/bookings/', {
            'service_type': 'maintenance', 'scheduled_date': '2027-01-15', 'design': self.design.id,
            'address': QUEZON_ADDRESS,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        tracker = self.ProjectTracker.objects.get(booking_id=response.data['id'])
        self.assertEqual((tracker.total_price, tracker.remaining_balance), (40000, 40000))
        detail = self.client.get(f"/api/bookings/{response.data['id']}/").data
        self.assertEqual(detail['tracker']['amount_paid'], 0.0)

    def test_record_payment(self):
        tracker = self.ProjectTracker.objects.create(booking=self.booking, total_price=40000, remaining_balance=40000)
        url = f'/api/projects/{tracker.id}/record-payment/'
        self._as(self.crew)
        self.assertEqual(self.client.post(url, {'amount': 1000}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self._as(self.admin)
        self.assertEqual(self.client.post(url, {'amount': 50000}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.post(url, {'amount': -5}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.post(url, {'amount': 12000, 'remarks': 'Downpayment'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        tracker.refresh_from_db()
        self.assertEqual(tracker.remaining_balance, 28000)
        self.assertTrue(tracker.history_logs.filter(remarks__contains='Downpayment').exists())

    def test_balance_cannot_exceed_price(self):
        tracker = self.ProjectTracker.objects.create(booking=self.booking, total_price=40000, remaining_balance=40000)
        self._as(self.admin)
        response = self.client.patch(f'/api/projects/{tracker.id}/', {'total_price': 30000}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_completing_tracker_finishes_booking(self):
        tracker = self.ProjectTracker.objects.create(booking=self.booking, total_price=40000, remaining_balance=0)
        self._as(self.admin)
        self.client.patch(f'/api/projects/{tracker.id}/update-status/', {'status': 'COMPLETED'}, format='json')
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, 'Finished')

    # ── clock-in geofence ───────────────────────────────────────────────────
    def _clock_in(self, lat=None, lng=None):
        body = {'booking_id': self.booking.id}
        if lat is not None:
            body.update(latitude=lat, longitude=lng)
        return self.client.post('/api/attendance/clock_in/', body, format='json')

    def test_clock_in_requires_assignment(self):
        self._as(self.other_crew)
        self.assertEqual(self._clock_in(*self.SITE).status_code, status.HTTP_403_FORBIDDEN)

    def test_clock_in_requires_gps_when_site_is_pinned(self):
        self._as(self.crew)
        self.assertEqual(self._clock_in().status_code, status.HTTP_400_BAD_REQUEST)

    def test_clock_in_rejects_far_away(self):
        self._as(self.crew)
        response = self._clock_in(self.SITE[0] + 0.01, self.SITE[1])  # ~1.1 km north
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('m from the job site', response.data['error'])

    def test_clock_in_on_site(self):
        self._as(self.crew)
        self.assertEqual(self._clock_in(self.SITE[0] + 0.0001, self.SITE[1]).status_code, status.HTTP_201_CREATED)

    def test_clock_in_rejected_after_submission(self):
        self.booking.status = 'For Review'
        self.booking.save()
        self._as(self.crew)
        self.assertEqual(self._clock_in(*self.SITE).status_code, status.HTTP_400_BAD_REQUEST)


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class ProjectHubTests(APITestCase):
    """Phase 0 crew photos + Phase 1 portfolio workflow."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)

    def setUp(self):
        from apps.library.models import StaffProfile, ServiceBooking, GardenDesign, ProjectTracker, ServiceReview
        self.admin = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.admin, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True, first_name='Jun')
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.other_crew = User.objects.create_user(username='crew2', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.other_crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw', first_name='Maria', last_name='Santos')

        design = GardenDesign.objects.create(
            name='D', total_cost=85000, user=self.customer, dimensions={'width': 10, 'length': 12},
            plant_breakdown=[{'plant_id': '999', 'name': 'Bird of Paradise', 'quantity': 4}],
        )
        self.booking = ServiceBooking.objects.create(
            user=self.customer, service_type='Softscape', scheduled_date='2026-10-01', status='For Review',
            design=design, service_address='12 Mabini St., Makati, Metro Manila',
        )
        self.booking.assigned_crew.add(self.crew)
        ProjectTracker.objects.create(booking=self.booking, total_price=85000, remaining_balance=0)
        ServiceReview.objects.create(booking=self.booking, user=self.customer, rating=5, comment='Beautiful work!')

    def _as(self, user):
        if user is None:
            self.client.credentials()
        else:
            self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _upload(self, phase='AFTER'):
        return self.client.post(f'/api/bookings/{self.booking.id}/progress-media/',
                                {'construction_phase': phase, 'file': _photo_with_gps(), 'description': 'Done'},
                                format='multipart')

    def _sign_off(self):
        self._as(self.admin)
        r = self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'Finished'}, format='json')
        self.assertEqual(r.status_code, 200)
        from apps.library.models import PortfolioProject
        return PortfolioProject.objects.get(booking=self.booking)

    # ── Phase 0: crew progress photos ───────────────────────────────────────
    def test_crew_upload_strips_gps_metadata(self):
        from PIL import Image
        from apps.library.models import ProjectProgressMedia
        self._as(self.crew)
        r = self._upload()
        self.assertEqual(r.status_code, 201, r.data)
        stored = ProjectProgressMedia.objects.get(pk=r.data['id'])
        with Image.open(stored.file_path.path) as img:
            self.assertEqual(len(img.getexif()), 0)

    def test_upload_permissions(self):
        self._as(self.other_crew)
        self.assertEqual(self._upload().status_code, 404)   # not assigned → can't see the booking
        self._as(self.customer)
        self.assertEqual(self._upload().status_code, 403)
        self.assertEqual(self.client.get(f'/api/bookings/{self.booking.id}/progress-media/').status_code, 200)

    def test_upload_rejects_non_images(self):
        self._as(self.crew)
        r = self.client.post(f'/api/bookings/{self.booking.id}/progress-media/',
                             {'construction_phase': 'AFTER', 'file': SimpleUploadedFile('x.jpg', b'not an image')},
                             format='multipart')
        self.assertEqual(r.status_code, 400)

    # ── Phase 1: portfolio ──────────────────────────────────────────────────
    def test_sign_off_drafts_portfolio_and_asks_consent(self):
        from apps.library.models import Notification
        self._as(self.crew)
        self._upload('BEFORE')
        self._upload('AFTER')
        project = self._sign_off()
        self.assertEqual(project.status, 'draft')
        self.assertEqual(project.title, 'Softscape / Planting Services in Makati')
        self.assertEqual(project.city, 'Makati')
        self.assertEqual(project.price_band, '₱50K – ₱100K')
        self.assertEqual(project.lot_area_sqm, 120.0)
        self.assertEqual(project.consent.status, 'pending')
        self.assertEqual(project.media.count(), 2)
        self.assertFalse(project.media.filter(is_public=True).exists())
        self.assertEqual(project.cover.kind, 'after')
        self.assertTrue(Notification.objects.filter(user=self.customer, message__contains='feature your garden').exists())

    def test_publish_requires_consent_and_public_photo(self):
        self._as(self.crew)
        self._upload('AFTER')
        project = self._sign_off()
        publish = f'/api/portfolio/{project.id}/publish/'
        r = self.client.post(publish)
        self.assertEqual(r.status_code, 400)
        self.assertIn('consent', r.data['error'])

        self._as(self.customer)
        r = self.client.post(f'/api/portfolio/mine/{project.id}/consent/',
                             {'decision': 'grant', 'name_display': 'initials', 'include_review': True}, format='json')
        self.assertEqual(r.status_code, 200)

        self._as(self.admin)
        self.assertIn('no photos', self.client.post(publish).data['error'])
        media = project.media.first()
        self.client.patch(f'/api/portfolio/{project.id}/media/{media.id}/', {'is_public': True}, format='json')
        self.assertEqual(self.client.post(publish).status_code, 200)

        # Public views: no login, privacy-safe fields only
        self._as(None)
        listing = self.client.get('/api/portfolio/public/').data
        self.assertEqual([p['slug'] for p in listing['results']], [project.slug])
        detail = self.client.get(f'/api/portfolio/public/{project.slug}/').data
        self.assertEqual(detail['client'], 'Maria S.')
        self.assertEqual(detail['testimonial']['rating'], 5)
        self.assertEqual(detail['price_band'], '₱50K – ₱100K')
        self.assertEqual(detail['plants'][0]['name'], 'Bird of Paradise')
        self.assertTrue(detail['verified']['signed_off'])
        body = str(detail)
        for private in ('Mabini', '85000', 'Santos', "'cust'", 'Metro Manila'):
            self.assertNotIn(private, body)

    def test_unpublished_project_is_private(self):
        self._as(self.crew)
        self._upload()
        project = self._sign_off()
        url = f'/api/portfolio/public/{project.slug}/'
        self._as(None)
        self.assertEqual(self.client.get(url).status_code, 404)
        self._as(self.customer)
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data['is_preview'])
        self.assertEqual(r.data['client'], 'Private client')  # no consent yet → anonymous

    def test_withdrawing_consent_unpublishes(self):
        self._as(self.crew)
        self._upload()
        project = self._sign_off()
        project.media.update(is_public=True)
        self._as(self.customer)
        self.client.post(f'/api/portfolio/mine/{project.id}/consent/', {'decision': 'grant'}, format='json')
        self._as(self.admin)
        self.client.post(f'/api/portfolio/{project.id}/publish/')
        self._as(self.customer)
        self.client.post(f'/api/portfolio/mine/{project.id}/consent/', {'decision': 'withdraw'}, format='json')
        project.refresh_from_db()
        self.assertEqual(project.status, 'draft')
        self.assertEqual(project.consent.status, 'withdrawn')

    def test_house_photos_hidden_unless_customer_allows(self):
        self._as(self.crew)
        self._upload('BEFORE')
        self._upload('AFTER')
        project = self._sign_off()
        project.media.update(is_public=True)
        house = project.media.get(kind='after')
        self.client.patch(f'/api/portfolio/{project.id}/media/{house.id}/', {'shows_house': True}, format='json')

        self._as(self.customer)
        self.client.post(f'/api/portfolio/mine/{project.id}/consent/',
                         {'decision': 'grant', 'show_house': 'false'}, format='json')
        self._as(self.admin)
        self.assertEqual(self.client.post(f'/api/portfolio/{project.id}/publish/').status_code, 200)

        self._as(None)
        detail = self.client.get(f'/api/portfolio/public/{project.slug}/').data
        self.assertNotIn(house.id, [m['id'] for m in detail['media']])
        self.assertNotIn(house.image.name.split('/')[-1], detail['cover_url'] or '')

    def test_city_from_address_never_returns_street(self):
        from apps.library.portfolio import city_from_address
        cases = {
            '12 Mabini St., Makati, Metro Manila': 'Makati',
            'Pinag-isa, Cotta, Lucena, 2nd District, Calabarzon, 4301, Philippines': 'Lucena',
            'Brgy. Ibabang Polo, Pagbilao, Quezon, Calabarzon, 4302, Philippines': 'Pagbilao',
            '19 Molave Rd., Cainta, Rizal': 'Cainta',
            'Lot 5 Blk 3, Greenwoods Subd., Pasig': 'Pasig',
            'Lucena City, Quezon': 'Lucena City',
            'Tarlac': 'Tarlac',
            '12 Mabini St., Metro Manila': '',
            '': '',
        }
        for address, city in cases.items():
            self.assertEqual(city_from_address(address), city, address)

    # ── Phase 2: showcase & track record ────────────────────────────────────
    def test_detail_has_3d_layout_and_shop_links_but_no_reference_photo(self):
        from apps.library.models import InventoryItem
        plant = InventoryItem.objects.create(name='Bird of Paradise', category='plant', unit_price=450, stock_quantity=3)
        design = self.booking.design
        design.placed_items = [{'plant_id': str(plant.id), 'x': 1, 'z': 2, 'rotation': 0}]
        design.reference_image_url = 'http://example.com/media/house-front.jpg'
        design.save()
        self._as(self.crew)
        self._upload('AFTER')
        project = self._sign_off()
        project.media.update(is_public=True)
        self._as(self.customer)
        self.client.post(f'/api/portfolio/mine/{project.id}/consent/', {'decision': 'grant'}, format='json')
        self._as(self.admin)
        self.client.post(f'/api/portfolio/{project.id}/publish/')

        self._as(None)
        detail = self.client.get(f'/api/portfolio/public/{project.slug}/').data
        self.assertEqual(detail['design']['width'], 10)
        self.assertEqual(len(detail['design']['placed_items']), 1)
        self.assertEqual(detail['plants'][0]['product_id'], plant.id)  # matched by name
        self.assertEqual(detail['plants'][0]['product']['price'], 450.0)
        self.assertNotIn('house-front', str(detail))

    def test_track_record_counts_real_jobs_and_hides_private_credentials(self):
        import datetime
        from apps.library.models import BusinessCredential
        project = self._sign_off()
        design = project.booking.design
        design.plant_breakdown = design.plant_breakdown + [   # a bench isn't a plant installed
            {'plant_id': '998', 'name': 'Outdoor bench', 'quantity': 2, 'category': 'furniture'}]
        design.save(update_fields=['plant_breakdown'])
        today = datetime.date.today()
        BusinessCredential.objects.create(kind='permit', title="Mayor's Permit", issuer='City of Lucena',
                                          reference_no='MP-123', expires_on=today + datetime.timedelta(days=200))
        BusinessCredential.objects.create(kind='permit', title='Old Permit', expires_on=today - datetime.timedelta(days=1))
        BusinessCredential.objects.create(kind='award', title='Internal note', is_public=False)

        self._as(None)
        data = self.client.get('/api/portfolio/track-record/').data
        stats = data['stats']
        self.assertEqual(stats['projects_completed'], 1)
        self.assertEqual(stats['area_sqm'], 120)
        self.assertEqual(stats['plants_installed'], 4)
        self.assertEqual(stats['average_rating'], 5.0)
        self.assertEqual(stats['repeat_customers'], 0)
        self.assertEqual([c['title'] for c in data['credentials']], ["Mayor's Permit"])
        self.assertEqual(data['credentials'][0]['reference_no'], '')  # hidden unless the admin opts in

    def test_showcase_pairs_follow_privacy_rules(self):
        from apps.library.models import PortfolioMedia
        self._as(self.crew)
        self._upload('BEFORE')
        self._upload('AFTER')
        project = self._sign_off()
        self._as(None)
        self.assertEqual(self.client.get('/api/portfolio/showcase/').data['results'], [])  # draft: nothing public

        project.status = 'published'
        project.save()
        project.media.update(is_public=True)
        rows = self.client.get('/api/portfolio/showcase/').data['results']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['slug'], project.slug)
        self.assertTrue(rows[0]['before_url'] and rows[0]['after_url'])
        self.assertIsNone(rows[0]['render_url'])

        # A "before" shot showing the house is hidden without the customer's consent → no pair left
        project.media.filter(kind='before').update(shows_house=True)
        self.assertEqual(self.client.get('/api/portfolio/showcase/').data['results'], [])
        # ...but a 3D design render paired with the finished photo still makes the showcase
        PortfolioMedia.objects.create(project=project, kind='render', is_public=True,
                                      image=SimpleUploadedFile('render.jpg', _photo_with_gps().read()))
        rows = self.client.get('/api/portfolio/showcase/').data['results']
        self.assertEqual((rows[0]['before_url'], bool(rows[0]['render_url'])), (None, True))

    def test_credentials_admin_only_and_validated(self):
        url = '/api/business-credentials/'
        for user in (None, self.crew, self.customer):
            self._as(user)
            self.assertIn(self.client.get(url).status_code, (401, 403))
        self._as(self.admin)
        bad = self.client.post(url, {'title': 'X', 'document': SimpleUploadedFile('x.exe', b'MZ')}, format='multipart')
        self.assertEqual(bad.status_code, 400)
        r = self.client.post(url, {'title': 'BIR COR', 'kind': 'registration', 'issued_on': '2026-01-10',
                                   'expires_on': '2025-01-01'}, format='json')
        self.assertIn('expires_on', r.data)
        r = self.client.post(url, {'title': 'BIR COR', 'kind': 'registration',
                                   'document': SimpleUploadedFile('cor.pdf', b'%PDF-1.4')}, format='multipart')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(r.data['document_url'].endswith('.pdf'))

    def test_portfolio_admin_api_is_office_only(self):
        for user in (self.crew, self.customer):
            self._as(user)
            self.assertEqual(self.client.get('/api/portfolio/').status_code, 403)
        self._as(self.admin)
        self.assertEqual(self.client.get('/api/portfolio/').status_code, 200)

    def test_customer_cannot_answer_for_someone_else(self):
        project = self._sign_off()
        self._as(self.other_crew)
        r = self.client.post(f'/api/portfolio/mine/{project.id}/consent/', {'decision': 'grant'}, format='json')
        self.assertEqual(r.status_code, 404)


# ─── When a job was finished (ServiceBooking.finished_at) ─────────────────────────────────────────

class FinishedAtTests(APITestCase):
    """finished_at: stamped on sign-off (every path), cleared on reopen, never re-dated by later edits;
    analytics and reports date finished work by it, falling back to the scheduled date."""

    def setUp(self):
        from django.utils import timezone
        from apps.library.models import ServiceBooking
        self.admin = User.objects.create_superuser(username='fa-owner', password='pw')
        self.customer = User.objects.create_user(username='fa-cust', password='pw')
        self.today = timezone.localdate()
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='landscaping',
                                                     scheduled_date=self.today - timedelta(days=60), status='Installing')
        self.client.force_authenticate(self.admin)

    def test_sign_off_stamps_and_reopen_clears(self):
        r = self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'Finished'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.booking.refresh_from_db()
        self.assertIsNotNone(self.booking.finished_at)
        self.assertEqual(self.booking.finish_date(), self.today)          # the sign-off day, not 60 days ago
        detail = self.client.get(f'/api/bookings/{self.booking.id}/').data
        self.assertIsNotNone(detail['finished_at'])                        # in the booking API (read-only)
        self.client.patch(f'/api/bookings/{self.booking.id}/', {'finished_at': '2020-01-01T00:00:00Z'}, format='json')
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.finish_date(), self.today)          # clients can't rewrite it
        self.client.patch(f'/api/bookings/{self.booking.id}/update_status/', {'status': 'Installing'}, format='json')
        self.booking.refresh_from_db()
        self.assertIsNone(self.booking.finished_at)                       # reopened: not finished any more

    def test_tracker_completion_stamps_it_too(self):
        from apps.library.models import ProjectTracker
        tracker = ProjectTracker.objects.create(booking=self.booking, total_price=5000, remaining_balance=0)
        self.client.patch(f'/api/projects/{tracker.id}/update-status/', {'status': 'COMPLETED'}, format='json')
        self.booking.refresh_from_db()
        self.assertEqual((self.booking.status, self.booking.finish_date()), ('Finished', self.today))

    def test_editing_a_finished_job_keeps_its_date_and_update_fields_saves_it(self):
        import datetime
        from django.utils import timezone
        from apps.library.models import ServiceBooking
        self.booking.status = 'Finished'
        self.booking.save(update_fields=['status'])                       # finished_at must be saved too
        stamped = ServiceBooking.objects.get(pk=self.booking.pk).finished_at
        self.assertIsNotNone(stamped)
        earlier = timezone.now() - datetime.timedelta(days=10)
        ServiceBooking.objects.filter(pk=self.booking.pk).update(finished_at=earlier)
        b = ServiceBooking.objects.get(pk=self.booking.pk)
        b.staff_notes = 'touch-up'
        b.save()
        self.assertEqual(ServiceBooking.objects.get(pk=b.pk).finished_at, earlier)   # not re-dated

    def test_created_as_finished_gets_no_made_up_date(self):
        from apps.library.models import ServiceBooking
        b = ServiceBooking.objects.create(user=self.customer, service_type='maintenance',
                                          scheduled_date=self.today - timedelta(days=5), status='Finished')
        self.assertIsNone(b.finished_at)
        self.assertEqual(b.finish_date(), self.today - timedelta(days=5))  # falls back to the scheduled day

    def test_migration_copies_first_sign_off_from_the_history(self):
        import datetime
        from importlib import import_module
        from django.apps import apps as registry
        from django.utils import timezone
        from apps.library.models import ProjectHistoryLog, ProjectTracker, ServiceBooking
        ServiceBooking.objects.filter(pk=self.booking.pk).update(status='Finished', finished_at=None)
        tracker = ProjectTracker.objects.create(booking=self.booking, total_price=5000, remaining_balance=0)
        first = ProjectHistoryLog.objects.create(project=tracker, status_reached='COMPLETED')
        ProjectHistoryLog.objects.create(project=tracker, status_reached='CUSTOMER_FEEDBACK')
        when = timezone.now() - datetime.timedelta(days=20)
        ProjectHistoryLog.objects.filter(pk=first.pk).update(timestamp=when)
        import_module('apps.library.migrations.0084_booking_finished_at').copy_sign_off_dates(registry, None)
        self.assertEqual(ServiceBooking.objects.get(pk=self.booking.pk).finished_at, when)   # the first one

    def test_income_counts_on_the_sign_off_day(self):
        from apps.library.models import ServiceBooking
        from django.utils import timezone
        ServiceBooking.objects.filter(pk=self.booking.pk).update(status='Finished', finished_at=timezone.now())
        ServiceBooking.objects.create(user=self.customer, service_type='maintenance',   # no sign-off date
                                      scheduled_date=self.today - timedelta(days=3), status='Finished')
        data = self.client.get(reverse('income-analytics'), {'range': '30d'}).data
        self.assertEqual(data['landscape']['earned_count'], 2)   # scheduled 60 days ago, finished today: in
        self.assertEqual(data['landscape']['finish_date_estimated_count'], 1)

    def test_balance_ages_from_the_finish_day(self):
        from apps.library.models import ProjectTracker, ServiceBooking
        from django.utils import timezone
        ServiceBooking.objects.filter(pk=self.booking.pk).update(
            status='Finished', finished_at=timezone.now() - timedelta(days=5))
        ProjectTracker.objects.create(booking=self.booking, total_price=5000, remaining_balance=2000)
        data = self.client.get('/api/reports/balances/').data
        row = data['owed'][0]
        self.assertEqual((row['days_since_job'], row['job_date_estimated']), (5, False))   # not 60
        self.assertEqual(data['aging'][0]['count'], 1)                                     # 0–30 days

    def test_crew_output_counts_finished_jobs_in_the_month_they_were_finished(self):
        from apps.library.models import ServiceBooking, StaffProfile
        from django.utils import timezone
        crew = User.objects.create_user(username='fa-crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=crew, role='FIELD_CREW')
        self.booking.assigned_crew.add(crew)
        ServiceBooking.objects.filter(pk=self.booking.pk).update(status='Finished', finished_at=timezone.now())
        start = (self.today - timedelta(days=6)).isoformat()
        data = self.client.get('/api/reports/crew/', {'from': start, 'to': self.today.isoformat()}).data
        row = next(r for r in data['crew'] if r['name'] == 'fa-crew')
        self.assertEqual(row['jobs_finished'], 1)    # scheduled 60 days ago, but finished this week


class ProjectsBoardTests(APITestCase):
    """GET /api/projects/board/: the office's view of every project (project_board.py)."""

    def setUp(self):
        from apps.library.models import StaffProfile
        from django.utils import timezone
        self.today = timezone.localdate()
        self.admin = User.objects.create_user(username='pb-admin', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.admin, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='pb-crew', password='pw', is_staff=True, first_name='Cris')
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='pb-cust', password='pw', first_name='Ana')
        self.client.force_authenticate(self.admin)

    def job(self, status, days, end_in=None, crew=False, owed=1000, service='Softscape'):
        from apps.library.models import ProjectTracker, ServiceBooking
        b = ServiceBooking.objects.create(user=self.customer, service_type=service, status=status,
                                          scheduled_date=self.today + timedelta(days=days))
        ProjectTracker.objects.create(booking=b, total_price=5000, remaining_balance=owed, status='PLANTING',
                                      estimated_end_date=None if end_in is None else self.today + timedelta(days=end_in))
        if crew:
            b.assigned_crew.add(self.crew)
        return b

    def board(self, **params):
        res = self.client.get('/api/projects/board/', params)
        self.assertEqual(res.status_code, 200, res.content)
        return res.data

    def row(self, data, booking):
        return next(r for r in data['results'] if r['id'] == booking.id)

    def test_only_the_office_and_admins_can_open_it(self):
        for user in (self.crew, self.customer):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get('/api/projects/board/').status_code, 403)
            self.assertEqual(self.client.get('/api/projects/board/export/').status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get('/api/projects/board/').status_code, 401)

    def test_on_track_job_shows_both_progress_measures(self):
        from apps.library.models import ProjectMilestone
        b = self.job('Installing', -1, end_in=5, crew=True)
        ProjectMilestone.objects.create(booking=b, phase='site_prep', completion_pct=100)
        r = self.row(self.board(), b)
        self.assertEqual(r['delays'], [])
        self.assertEqual((r['office_stage'], r['office_pct'], r['crew_stages_done'], r['crew_stages_total']),
                         ('PLANTING', 70, 1, 3))
        self.assertEqual(r['crew'][0]['name'], 'Cris')
        self.assertEqual((r['total_price'], r['paid'], r['balance']), (5000.0, 4000.0, 1000.0))

    def test_overdue_uses_target_end_date_then_visit_date(self):
        late = self.job('Preparing', -10, end_in=-4)
        not_yet = self.job('Preparing', -10, end_in=3)       # visit passed, target not reached
        no_target = self.job('Pending', -2)
        data = self.board()
        self.assertEqual((self.row(data, late)['delays'], self.row(data, late)['days_late']), (['overdue'], 4))
        self.assertEqual(self.row(data, not_yet)['delays'], [])
        self.assertEqual(self.row(data, no_target)['delays'], ['overdue'])

    def test_stalled_when_the_crew_goes_quiet(self):
        from apps.library.models import Attendance
        from apps.library.project_board import STALL_DAYS
        from django.utils import timezone
        quiet = self.job('Installing', -6, end_in=10, crew=True)
        Attendance.objects.create(staff=self.crew, booking=quiet, clock_in_time=timezone.now() - timedelta(days=4))
        busy = self.job('Installing', -6, end_in=10, crew=True)
        Attendance.objects.create(staff=self.crew, booking=busy, clock_in_time=timezone.now() - timedelta(hours=3))
        never_started = self.job('Preparing', -STALL_DAYS, end_in=10, crew=True)
        just_due = self.job('Preparing', -(STALL_DAYS - 1), end_in=10, crew=True)
        no_crew = self.job('Preparing', -10, end_in=10)       # that is "needs crew", not stalled
        data = self.board()
        self.assertEqual(self.row(data, quiet)['delays'], ['stalled'])
        self.assertEqual(self.row(data, busy)['delays'], [])
        self.assertEqual(self.row(data, never_started)['delays'], ['stalled'])
        self.assertEqual(self.row(data, just_due)['delays'], [])
        self.assertEqual(self.row(data, no_crew)['delays'], [])
        self.assertEqual(data['totals']['needs_crew'], 1)

    def test_waiting_for_sign_off(self):
        from apps.library.models import ProjectMilestone
        from apps.library.project_board import REVIEW_DAYS
        old = self.job('For Review', -8, end_in=10, crew=True)
        m = ProjectMilestone.objects.create(booking=old, phase='final_inspection', completion_pct=100)
        ProjectMilestone.objects.filter(pk=m.pk).update(updated_at=m.updated_at - timedelta(days=REVIEW_DAYS + 1))
        fresh = self.job('For Review', -8, end_in=10, crew=True)
        ProjectMilestone.objects.create(booking=fresh, phase='final_inspection', completion_pct=100)
        data = self.board()
        self.assertEqual(self.row(data, old)['delays'], ['review'])
        self.assertEqual(self.row(data, fresh)['delays'], [])
        self.assertEqual(data['results'][0]['id'], old.id)    # delayed first

    def test_finished_and_cancelled_are_never_delayed_and_stay_out_of_open(self):
        done = self.job('Finished', -30, end_in=-20)
        gone = self.job('Cancelled', -30, end_in=-20)
        self.assertEqual(self.board()['count'], 0)
        self.assertEqual(self.row(self.board(scope='finished'), done)['delays'], [])
        self.assertEqual(self.row(self.board(scope='cancelled'), gone)['delays'], [])
        self.assertEqual(self.board(scope='all')['count'], 2)

    def test_filters_and_totals(self):
        a = self.job('Installing', -1, end_in=5, crew=True, service='hardscaping')
        b = self.job('Preparing', -9, end_in=-1, owed=0)
        self.job('Cancelled', -1, owed=9999)                  # cancelled balances are not owed
        self.job('Finished', -40, owed=500)
        self.assertEqual([r['id'] for r in self.board(crew=self.crew.id)['results']], [a.id])
        self.assertEqual([r['id'] for r in self.board(service='hardscaping')['results']], [a.id])
        self.assertEqual([r['id'] for r in self.board(delayed='1')['results']], [b.id])
        self.assertEqual([r['id'] for r in self.board(owing='1')['results']], [a.id])
        self.assertEqual(self.board(q=str(b.id))['results'][0]['id'], b.id)
        t = self.board(scope='finished')['totals']           # totals ignore the filters
        self.assertEqual((t['open'], t['delayed'], t['overdue'], t['in_field'], t['balance_owed']),
                         (2, 1, 1, 1, 1500.0))

    def test_paging_and_query_count_do_not_grow_with_rows(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        for i in range(30):
            self.job('Preparing', -i, end_in=1, crew=i % 2 == 0)
        data = self.board(page_size=10, page=3)
        self.assertEqual((data['count'], data['pages'], data['page'], len(data['results'])), (30, 3, 3, 10))
        with CaptureQueriesContext(connection) as small:
            self.board(scope='all', page_size=5)
        with CaptureQueriesContext(connection) as big:
            self.board(scope='all', page_size=30)
        self.assertEqual(len(small), len(big))

    def test_booking_without_tracker_still_shows(self):
        from apps.library.models import ServiceBooking
        b = ServiceBooking.objects.create(user=self.customer, service_type='maintenance', status='Pending',
                                          scheduled_date=self.today + timedelta(days=2))
        r = self.row(self.board(), b)
        self.assertEqual((r['tracker_id'], r['office_stage'], r['balance'], r['delays']), (None, None, None, []))

    def test_csv_export(self):
        self.job('Preparing', -9, end_in=-2)
        self.job('Preparing', 2, end_in=5)
        res = self.client.get('/api/projects/board/export/', {'delayed': '1'})
        self.assertEqual(res.status_code, 200)
        lines = b''.join(res.streaming_content).decode('utf-8-sig').strip().splitlines()
        self.assertEqual(len(lines), 2)                       # header + the one delayed project
        self.assertIn('Overdue', lines[1])


class ProjectLengthTests(APITestCase):
    """Panel revision 4: working days from the design's work at the rate card's work rates, divided by the crew;
    the end date follows the estimate (skipping Sundays and blocked days) until the office types its own (duration.py)."""

    def setUp(self):
        import datetime
        from apps.library.models import GardenDesign, PricingSettings, ProjectTracker, ServiceBooking, StaffProfile
        self.dt = datetime
        self.ps = PricingSettings.current()
        self.office = User.objects.create_user('office', 'o@example.com', 'pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = []
        for name in ('ana', 'ben'):
            u = User.objects.create_user(name, f'{name}@example.com', 'pw', is_staff=True, first_name=name.title())
            StaffProfile.objects.create(user=u, role='FIELD_CREW')
            self.crew.append(u)
        self.customer = User.objects.create_user('cust', 'c@example.com', 'pw')
        # 299 low plants = 29.9 crew-hours: 2 crew × 6.5 h → 2.3 days → 3 working days
        self.design = GardenDesign.objects.create(name='D', total_cost=40000, user=self.customer,
                                                  dimensions={'width': 12, 'length': 12.5},
                                                  cost_estimate={'work': {'low': 299}})
        friday = datetime.date(2030, 1, 4)
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Preparing',
                                                     scheduled_date=friday, design=self.design)
        self.tracker = ProjectTracker.objects.create(booking=self.booking, total_price=40000, remaining_balance=40000)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _tracker(self):
        self.tracker.refresh_from_db()
        return self.tracker

    def test_crew_hours_from_known_quantities(self):
        from apps.library.pricing import work_hours
        work = {'tall': 2, 'mid': 10, 'low': 20, 'groundcover': 4, 'other': 2, 'stone': 10,
                'prepared_sqm': 100, 'beds_sqm': 40, 'turf_sqm': 60, 'edging_m': 30}
        # 3 + 4 + 2 + 1 (groundcover) + 1 (features) + 1 (stones, a fifth) + 12 + 8 + 4.8 + 6
        self.assertEqual(work_hours(work, self.ps), 42.8)

    def test_more_crew_means_fewer_days(self):
        from apps.library.pricing import days_for
        self.assertEqual([(d['low'], d['high']) for d in (days_for(42.8, n, self.ps) for n in (1, 2, 3))],
                         [(7, 9), (4, 5), (3, 3)])
        self.assertIsNone(days_for(0, 2, self.ps))
        self.assertEqual(days_for(6.6, 1, self.ps)['low'], 1)   # a few minutes over isn't another day

    def test_every_installed_estimate_says_how_long(self):
        from apps.library.models import InventoryItem
        palm = InventoryItem.objects.create(name='Palm', category='plant', unit_price=900, stock_quantity=50, real_world_size=4)
        r = self.client.post('/api/pricing/estimate/', {'items': [{'product_id': palm.id, 'quantity': 4}], 'area_sqm': 150},
                             format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['work']['tall'], 4)
        self.assertEqual(r.data['work']['crew_hours'], 4 * 1.5 + 150 * 0.12 + 150 * 0.2)
        self.assertEqual(r.data['duration'], {'crew_hours': 54.0, 'crew_count': 2, 'low': 5, 'high': 6})

    def test_end_date_skips_sundays_and_blocked_days(self):
        from apps.library.models import BlackoutDate
        BlackoutDate.objects.create(date=self.dt.date(2030, 1, 7))          # Monday
        self._as(self.office)
        r = self.client.post(f'/api/bookings/{self.booking.id}/assign_crew/', {'crew_ids': [u.id for u in self.crew]}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        t = self._tracker()
        self.assertEqual(t.work_estimate, {'crew_hours': 29.9, 'crew_count': 2, 'low': 3, 'high': 3})
        # Fri, Sat, (Sun), (blocked Mon), Tue
        self.assertEqual((t.estimated_end_date, t.end_date_source), (self.dt.date(2030, 1, 8), 'auto'))
        # One person: 4.6 days → 5–6, the end moves with the crew
        self.client.post(f'/api/bookings/{self.booking.id}/assign_crew/', {'crew_ids': [self.crew[0].id]}, format='json')
        self.assertEqual((self._tracker().work_estimate['low'], self._tracker().work_estimate['high']), (5, 6))
        self.assertEqual(self._tracker().estimated_end_date, self.dt.date(2030, 1, 11))   # 6 working days

    def test_an_office_date_is_never_overwritten(self):
        self._as(self.office)
        url = f'/api/projects/{self.tracker.id}/'
        r = self.client.patch(url, {'estimated_end_date': '2030-02-01'}, format='json')
        self.assertEqual((r.status_code, r.data['end_date_source']), (200, 'office'))
        self.client.post(f'/api/bookings/{self.booking.id}/assign_crew/', {'crew_ids': [self.crew[0].id]}, format='json')
        self.client.post(f'/api/bookings/{self.booking.id}/reschedule/', {'scheduled_date': '2030-01-11', 'reason': 'Rain'}, format='json')
        t = self._tracker()
        self.assertEqual(str(t.estimated_end_date), '2030-02-01')
        self.assertEqual(t.work_estimate['crew_count'], 1)                 # the estimate itself still updates
        r = self.client.patch(url, {'estimated_end_date': None}, format='json')   # cleared: back to the estimate
        self.assertEqual((r.data['end_date_source'], r.data['estimated_end_date']), ('auto', '2030-01-17'))

    def test_consultation_maintenance_and_unknown_work(self):
        from apps.library import duration
        from apps.library.models import ServiceBooking
        make = lambda kind: ServiceBooking(user=self.customer, service_type=kind, scheduled_date=self.dt.date(2030, 1, 4))   # noqa: E731
        self.assertEqual(duration.estimate(make('consultation'))['high'], 1)
        self.assertEqual(duration.estimate(make('maintenance'))['crew_count'], 1)
        self.assertIsNone(duration.estimate(make('hardscaping')))    # no design: nothing to go on, no end date

    def test_older_designs_are_counted_from_their_plant_list(self):
        from apps.library import duration
        from apps.library.models import InventoryItem
        shrub = InventoryItem.objects.create(name='Shrub', category='plant', unit_price=200, stock_quantity=50, real_world_size=1.2)
        self.design.cost_estimate = {'scope': 'existing'}
        self.design.plant_breakdown = [{'plant_id': str(shrub.id), 'name': 'Shrub', 'quantity': 25}]
        self.design.save()
        self.assertEqual(duration.design_work(self.design)['mid'], 25)
        self.assertEqual(duration.estimate(self.booking)['crew_hours'], 10.0)   # 25 × 0.4 h, no ground work

    def test_work_rates_are_hours_within_limits(self):
        self._as(self.office)
        self.assertEqual(self.client.patch('/api/pricing/', {'productive_hours_per_day': 0}, format='json').status_code, 400)
        self.assertEqual(self.client.patch('/api/pricing/', {'hours_tall': 30}, format='json').status_code, 400)
        r = self.client.patch('/api/pricing/', {'hours_tall': 2, 'productive_hours_per_day': 7}, format='json')
        self.assertEqual((r.status_code, r.data['hours_tall'], r.data['productive_hours_per_day']), (200, 2.0, 7.0))
        self.assertTrue(self.client.get('/api/pricing/').data['is_sample'] is False)

    def test_customers_see_days_not_crew_hours(self):
        from apps.library import duration
        duration.refresh(self.booking)
        self._as(self.customer)
        self.assertEqual(self.client.get(f'/api/projects/{self.tracker.id}/').data['work_estimate'], {'low': 3, 'high': 3})
        card = self.client.get(f'/api/bookings/{self.booking.id}/').data['tracker']
        self.assertEqual((card['work_days'], card['estimated_end_date']), ({'low': 3, 'high': 3}, self.dt.date(2030, 1, 7)))

    def test_the_crew_picker_shows_days_by_crew_size(self):
        self._as(self.office)
        data = self.client.get(f'/api/bookings/{self.booking.id}/crew-options/').data
        self.assertEqual(data['days_by_crew'], {1: {'low': 5, 'high': 6}, 2: {'low': 3, 'high': 3},
                                                3: {'low': 2, 'high': 2}, 4: {'low': 2, 'high': 2}})
