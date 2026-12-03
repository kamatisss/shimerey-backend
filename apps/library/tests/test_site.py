"""Site survey, photos, yard shape, sun, pools, addresses and maps."""
import os
import json
from unittest.mock import patch, MagicMock
from django.urls import reverse
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
import io
from django.core.files.uploadedfile import SimpleUploadedFile
from apps.library.models import InventoryItem
from .helpers import QUEZON_ADDRESS, designer_setup


class AddressTests(APITestCase):
    """Quezon-only addresses: PSGC town + barangay, street, landmark, a required map pin; address book."""

    def setUp(self):
        from apps.library.models import InventoryItem
        self.user = User.objects.create_user(username='buyer', password='pw12345!', email='b@example.com')
        self.client.force_authenticate(self.user)
        self.item = InventoryItem.objects.create(name='Fern', category='plant', unit_price=500, stock_quantity=10)

    def _order(self, address, method='cod'):
        body = {'customer_name': 'Buyer', 'customer_email': 'b@example.com', 'customer_phone': '09171234567',
                'payment_method': method, 'items': [{'id': self.item.id, 'quantity': 1}]}
        if address is not None:
            body['address'] = address
        return self.client.post('/api/checkout/', body, format='json')

    def test_areas_are_quezon_only_and_complete(self):
        r = self.client.get('/api/address-areas/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['province'], 'Quezon')
        names = {c['name'] for c in r.data['cities']}
        self.assertEqual(len(r.data['cities']), 41)                       # 39 municipalities + Tayabas + Lucena
        self.assertTrue({'Lucena City', 'Tayabas City', 'Sariaya', 'Polillo'} <= names)
        self.assertEqual(sum(len(c['barangays']) for c in r.data['cities']), 1242)
        self.assertIn('max-age', r['Cache-Control'])

    def test_order_saves_the_pin_and_a_readable_address(self):
        r = self._order(QUEZON_ADDRESS)
        self.assertEqual(r.status_code, 201, r.data)
        from apps.library.models import Order
        o = Order.objects.get()
        self.assertEqual((o.delivery_lat, o.delivery_lng), (13.9358, 121.6129))
        self.assertEqual(o.customer_address,
                         '12 Quezon Ave, Brgy. Barangay 1 (Pob.), Lucena City, Quezon · near beside the chapel')
        self.assertEqual(o.address_detail['barangay_code'], '045624002')

    def test_bad_addresses_are_refused_with_a_reason(self):
        cases = [
            (None, 'pin your location'),                                                  # nothing structured
            ({**QUEZON_ADDRESS, 'city_code': '137404000'}, 'within Quezon'),              # a Metro Manila city
            ({**QUEZON_ADDRESS, 'barangay_code': '045647001'}, 'barangay in Lucena'),     # a Tayabas barangay
            ({**QUEZON_ADDRESS, 'street': ''}, 'house number'),
            ({**QUEZON_ADDRESS, 'lat': None}, 'Drop the pin'),
            ({**QUEZON_ADDRESS, 'lat': 14.5995, 'lng': 120.9842}, 'outside Lucena City'),  # a pin in Manila
        ]
        for address, msg in cases:
            r = self._order(address)
            self.assertEqual(r.status_code, 400, address)
            self.assertIn(msg, r.data['error'], address)
        r = self.client.post('/api/checkout/', {'customer_name': 'B', 'customer_email': 'b@example.com',
                                                'customer_phone': '09171234567', 'customer_address': 'Lucena',
                                                'items': [{'id': self.item.id, 'quantity': 1}]}, format='json')
        self.assertEqual(r.status_code, 400)                                              # free text alone

    def test_booking_site_pin_drives_the_crew_check_in(self):
        r = self.client.post('/api/bookings/', {'service_type': 'maintenance', 'scheduled_date': '2027-02-01',
                                                'address': QUEZON_ADDRESS}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['site_lat'], r.data['site_lng']), (13.9358, 121.6129))
        self.assertIn('Lucena City', r.data['service_address'])
        booking_id = r.data['id']
        # The text and the pin can't be changed apart from each other
        self.client.patch(f'/api/bookings/{booking_id}/', {'service_address': 'Manila', 'site_lat': 1, 'site_lng': 1},
                          format='json')
        again = self.client.get(f'/api/bookings/{booking_id}/').data
        self.assertEqual((again['site_lat'], again['service_address']), (13.9358, r.data['service_address']))
        # A new pinned address is fine before work starts, refused after
        moved = {**QUEZON_ADDRESS, 'street': '14 Quezon Ave', 'lat': 13.9361}
        self.assertEqual(self.client.patch(f'/api/bookings/{booking_id}/', {'address': moved}, format='json').status_code, 200)
        from apps.library.models import ServiceBooking
        ServiceBooking.objects.filter(id=booking_id).update(status='Installing')
        r = self.client.patch(f'/api/bookings/{booking_id}/', {'address': QUEZON_ADDRESS}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('contact us', str(r.data))
        self.assertEqual(self.client.post('/api/bookings/', {'service_type': 'maintenance', 'scheduled_date': '2027-02-01'},
                                          format='json').status_code, 400)

    def test_address_book(self):
        url = '/api/addresses/'
        first = self.client.post(url, {**QUEZON_ADDRESS, 'label': 'Home', 'contact_phone': '0917 123 4567'}, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        self.assertTrue(first.data['is_default'])                                         # the first is the default
        self.assertEqual(first.data['contact_phone'], '09171234567')
        self.assertEqual(first.data['city'], 'Lucena City')
        work = self.client.post(url, {**QUEZON_ADDRESS, 'label': 'Work', 'street': '1 Rizal St'}, format='json').data
        self.assertFalse(work['is_default'])
        self.client.post(f"{url}{work['id']}/make_default/")
        self.assertEqual([a['label'] for a in self.client.get(url).data], ['Work', 'Home'])   # default first
        self.assertEqual(self.client.patch(f"{url}{first.data['id']}/", {'lat': 14.5995, 'lng': 120.9842},
                                           format='json').status_code, 400)               # the pin left town
        # Private: another customer sees none of it
        other = User.objects.create_user(username='other', password='pw12345!')
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get(url).data, [])
        self.assertEqual(self.client.get(f"{url}{work['id']}/").status_code, 404)
        self.client.force_authenticate(self.user)
        self.client.delete(f"{url}{work['id']}/")
        self.assertTrue(self.client.get(url).data[0]['is_default'])                       # Home takes over


class GisPhase3Tests(APITestCase):
    """Crew base pin (staff only) and the owner's Areas report (orders / bookings per Quezon town)."""

    def setUp(self):
        from apps.library.models import StaffProfile
        self.owner = User.objects.create_superuser(username='owner', password='pw12345!', email='o@example.com')
        self.crew = User.objects.create_user(username='crew', password='pw12345!', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw12345!', email='c@example.com')

    def test_crew_base_is_staff_only_and_inside_quezon(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.patch('/api/business/', {'base': {'lat': 14.5995, 'lng': 120.9842}},
                                           format='json').status_code, 400)                  # Manila: outside Quezon
        r = self.client.patch('/api/business/', {'base': {'lat': 13.9358, 'lng': 121.6129}}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['base'], {'lat': 13.9358, 'lng': 121.6129})
        self.client.force_authenticate(self.crew)
        self.assertEqual(self.client.get('/api/business/').data['base']['lat'], 13.9358)     # crew route start
        self.assertEqual(self.client.patch('/api/business/', {'base': None}, format='json').status_code, 403)
        self.client.force_authenticate(None)
        self.assertNotIn('base', self.client.get('/api/business/').data)                      # never public
        self.client.force_authenticate(self.customer)
        self.assertNotIn('base', self.client.get('/api/business/').data)

    def test_areas_report_counts_by_town(self):
        import datetime
        from django.utils import timezone
        from apps.library.models import Order, ServiceBooking
        from apps.library import addresses
        tayabas = {**QUEZON_ADDRESS, 'city_code': '045647000', 'barangay_code': '045647001', 'lat': 14.03, 'lng': 121.59}
        pinned = Order(customer_name='A', customer_email='a@example.com', total_price=1000, payment_method='cod', user=self.customer)
        addresses.apply_to_order(pinned, addresses.clean_address(QUEZON_ADDRESS))
        pinned.save()
        Order.objects.create(customer_name='B', customer_email='b@example.com', total_price=500, payment_method='cod',
                             customer_address='Purok 2, Brgy. Alitao, Tayabas, Quezon')                # older, text only
        Order.objects.create(customer_name='C', customer_email='c2@example.com', total_price=700, payment_method='cod',
                             customer_address='Somewhere, Quezon')                                   # no town: not guessed
        Order.objects.create(customer_name='D', customer_email='d@example.com', total_price=900, payment_method='cod',
                             status='Cancelled', customer_address='Lucena')                          # cancelled: left out
        b = ServiceBooking(user=self.customer, service_type='maintenance', scheduled_date=timezone.localdate())
        addresses.apply_to_booking(b, addresses.clean_address(tayabas))
        b.save()
        today = timezone.localdate()
        self.client.force_authenticate(self.owner)
        r = self.client.get('/api/reports/areas/', {'from': str(today - datetime.timedelta(days=7)), 'to': str(today)})
        self.assertEqual(r.status_code, 200, r.data)
        by = {t['name']: t for t in r.data['towns']}
        self.assertEqual((by['Lucena City']['orders'], by['Lucena City']['order_value']), (1, 1000.0))
        self.assertEqual((by['Tayabas City']['orders'], by['Tayabas City']['bookings']), (1, 1))
        self.assertEqual(by['Tayabas City']['customers'], 2)       # the text-only buyer and the booking customer
        self.assertNotIn('Quezon', by)                              # the province word never counts as the town 'Quezon'
        self.assertEqual(r.data['not_mapped'], {'orders': 1, 'bookings': 0})
        self.assertEqual(r.data['totals'], {'orders': 2, 'bookings': 1, 'towns_served': 2})
        csv = self.client.get('/api/reports/areas/', {'export': 'csv'})
        self.assertEqual(csv.status_code, 200)
        self.assertIn('Town / city', csv.content.decode('utf-8-sig'))
        self.client.force_authenticate(self.crew)
        self.assertEqual(self.client.get('/api/reports/areas/').status_code, 403)              # owner only


class BarangayLookupTests(APITestCase):
    """geo_lookup.py: map pin → town and barangay from the official boundaries (no outside service)."""

    def _areas(self):
        import json, os
        from django.conf import settings
        with open(os.path.join(settings.BASE_DIR, 'apps', 'library', 'data', 'quezon_areas.json'), encoding='utf-8') as f:
            return json.load(f)['cities']

    def test_every_barangay_has_a_boundary(self):
        from apps.library.geo_lookup import _bounds
        codes = {row['code'] for row in _bounds()}
        ours = {b['code'] for t in self._areas() for b in t['barangays']}
        self.assertEqual(codes, ours)
        self.assertEqual(len(codes), 1242)

    def test_known_places_land_in_their_own_barangay(self):
        """Barangay centres from OpenStreetMap (an independent source): most must land in their own barangay,
        and the town must be right far more often (a centre near a border can sit in the next barangay)."""
        from apps.library.geo_lookup import locate
        same_brgy = same_town = total = 0
        for town in self._areas():
            for b in town['barangays']:
                if not b.get('lat'):
                    continue
                total += 1
                found = locate(b['lat'], b['lng'])
                same_brgy += bool(found and found['barangay_code'] == b['code'])
                same_town += bool(found and found['city_code'] == town['code'])
        self.assertGreaterEqual(same_brgy / total, 0.90, f'{same_brgy}/{total} in their own barangay')
        self.assertGreaterEqual(same_town / total, 0.97, f'{same_town}/{total} in their own town')

    def test_lucena_and_tayabas_codes_line_up(self):
        """The two cities whose codes needed care (Lucena has its own code since 2023)."""
        from apps.library.geo_lookup import locate
        for name in ('Lucena City', 'Tayabas City'):
            town = next(t for t in self._areas() if t['name'] == name)
            hits = [locate(b['lat'], b['lng']) for b in town['barangays'] if b.get('lat')]
            self.assertTrue(any(h and h['city_code'] == town['code'] and h['city_name'] == name for h in hits), name)

    def test_outside_quezon_is_no_match(self):
        from apps.library.geo_lookup import locate
        self.assertIsNone(locate(14.5995, 120.9842))   # Manila
        self.assertIsNone(locate(12.0, 124.5))         # open sea, far south-east
        self.assertIsNone(locate('x', None))

    def test_inside_near_and_far_on_a_known_shape(self):
        from unittest import mock
        from apps.library import geo_lookup
        square = [{'code': '045601001', 'city': '045601000', 'bbox': [121.0, 14.0, 121.01, 14.01],
                   'rings': [[(121.0, 14.0), (121.01, 14.0), (121.01, 14.01), (121.0, 14.01), (121.0, 14.0)]]}]
        with mock.patch.object(geo_lookup, '_bounds', return_value=square):
            self.assertEqual(geo_lookup.locate(14.005, 121.005)['match'], 'inside')
            near = geo_lookup.locate(14.005, 121.0108)        # ~85 m east of the edge
            self.assertEqual((near['match'], near['barangay_code']), ('near', '045601001'))
            self.assertTrue(60 <= near['distance_m'] <= 110, near['distance_m'])
            self.assertIsNone(geo_lookup.locate(14.005, 121.013))   # ~320 m out: too far to guess

    def test_endpoint(self):
        town = next(t for t in self._areas() if t['name'] == 'Lucena City')
        b = next(x for x in town['barangays'] if x.get('lat'))
        r = self.client.get('/api/address-locate/', {'lat': b['lat'], 'lng': b['lng']})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['city_code'], town['code'])
        self.assertIn(r.data['match'], ('inside', 'near'))
        self.assertTrue(r.data['barangay_name'])
        self.assertEqual(self.client.get('/api/address-locate/', {'lat': 14.5995, 'lng': 120.9842}).data, {'match': None})
        self.assertEqual(self.client.get('/api/address-locate/', {'lat': 'abc', 'lng': 1}).status_code, 400)
        self.assertEqual(self.client.get('/api/address-locate/', {'lat': 95, 'lng': 1}).status_code, 400)


class SiteSurveyTests(APITestCase):
    """site_survey.py: what the customer marked on their yard (photo or plan) shapes every design."""

    setUp = designer_setup   # same catalogue and no real Gemini; not its tests

    def test_parse_cleans_and_clamps(self):
        from apps.library import site_survey as S
        s = S.parse({'items': [
            {'kind': 'clear', 'x0': 8, 'z0': -3, 'x1': 30, 'z1': 2, 'label': 'Driveway'},   # clamped into 10 × 12
            {'kind': 'clear', 'x0': 1, 'z0': 1, 'x1': 1.05, 'z1': 1.05},                    # a tap, not an area: dropped
            {'kind': 'keep', 'x': 5, 'z': 4, 'r': 99},                                      # canopy capped
            {'kind': 'entry', 'x': 5, 'z': 12, 'edge': 'front'},
            {'kind': 'screen', 'edge': 'left', 'a': 9, 'b': 2},
        ]}, 10, 12)
        kinds = [i['kind'] for i in s['items']]
        self.assertEqual(kinds, ['clear', 'keep', 'entry', 'screen'])
        self.assertEqual((s['items'][0]['x1'], s['items'][0]['z0']), (10.0, 0.0))
        self.assertEqual(s['items'][1]['r'], 8.0)
        self.assertEqual((s['items'][3]['a'], s['items'][3]['b']), (2.0, 9.0))
        for bad in ('nope', [{'kind': 'volcano'}], [{'kind': 'entry', 'x': 1, 'z': 1, 'edge': 'up'}],
                    [{'kind': 'keep', 'x': 'a', 'z': 1, 'r': 1}]):
            with self.assertRaises(S.SurveyError):
                S.parse(bad, 10, 12)
        self.assertEqual(S.parse(None, 10, 12), {'items': [], 'sun': None, 'outline': None})
        # Sun setup: compass degrees wrapped to 0–360, unknown house height → one storey
        self.assertEqual(S.parse({'sun': {'facing': -90, 'house': 'tower'}}, 10, 12)['sun'], {'facing': 270.0, 'house': 'one'})

    def test_designs_keep_marked_areas_and_trees_clear(self):
        from apps.library import layout_engine as E, site_survey as S
        survey = {'items': [
            {'kind': 'clear', 'x0': 0, 'z0': 6, 'x1': 3, 'z1': 12, 'label': 'Driveway'},   # front-left strip
            {'kind': 'keep', 'x': 8, 'z': 2.5, 'r': 1.5, 'label': 'Mango tree'},          # back-right tree
        ]}
        r = self.client.post(self.url, {**self.valid, 'site_survey': survey}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        site = E.Site(10, 12, rules=S.rules(S.parse(survey, 10, 12)))
        specs = {s.id: s for s in E.specs_from_inventory(__import__('apps.library.models', fromlist=['x']).InventoryItem.objects.all())}
        for d in r.data['designs']:
            planted = [p for p in d['plants'] if not p.get('is_existing')]
            self.assertTrue(planted)
            for p in planted:
                self.assertTrue(site.is_clear(specs[str(p['plant_id'])], p['x'], p['z']), (d['design_name'], p))
                self.assertFalse(0 <= p['x'] <= 3 and 6 <= p['z'] <= 12, (d['design_name'], p))      # not on the driveway
                self.assertGreater(((p['x'] - 8) ** 2 + (p['z'] - 2.5) ** 2) ** 0.5, 1.2, (d['design_name'], p))
            kept = [p for p in d['plants'] if p.get('is_existing')]
            self.assertEqual([(k['label'], k['x'], k['z'], k['r']) for k in kept], [('Mango tree', 8.0, 2.5, 1.5)])
            self.assertTrue(any('kept clear the 1 area' in n and '1 tree' in n for n in d['adjustments']), d['adjustments'])
        self.assertEqual(len(r.data['site_survey']['items']), 2)

    def test_a_bad_survey_is_refused_and_edits_respect_the_marks(self):
        r = self.client.post(self.url, {**self.valid, 'site_survey': 'not json'}, format='json')
        self.assertEqual(r.status_code, 400)
        survey = {'items': [{'kind': 'clear', 'x0': 0, 'z0': 0, 'x1': 10, 'z1': 3}]}   # the whole back strip
        r = self.client.post('/api/layout-review/', {
            'plants': [{'plant_id': 2, 'x': 5, 'z': 1.5}], 'lot_width': 10, 'lot_length': 12, 'site_survey': survey,
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(any(n['kind'] == 'keep_clear' for n in r.data['notes']), r.data['notes'])


class PhotoBasisTests(APITestCase):
    """The yard photo shapes the design: marks on it, what its reading found (accepted), its size or shape and its
    grass; the results and the proposal say so ("Based on your yard photo, we …")."""

    setUp = designer_setup

    PHOTO_SURVEY = {
        'items': [
            {'kind': 'clear', 'x0': 0, 'z0': 8, 'x1': 3, 'z1': 12, 'label': 'Patio', 'src': 'found'},
            {'kind': 'clear', 'x0': 6, 'z0': 10, 'x1': 7, 'z1': 12, 'label': 'Path', 'src': 'found'},
            {'kind': 'keep', 'x': 8, 'z': 2.5, 'r': 1.5, 'label': 'Mango tree', 'src': 'photo'},
            {'kind': 'entry', 'x': 5, 'z': 12, 'edge': 'front'},                      # marked on the plan
        ],
        'photo': {'lined_up': True, 'sized': True, 'shaped': False, 'grass': 0.72},
    }

    def test_parse_keeps_where_marks_came_from(self):
        from apps.library import site_survey as S
        s = S.parse(self.PHOTO_SURVEY, 10, 12)
        self.assertEqual([i.get('src') for i in s['items']], ['found', 'found', 'photo', None])
        self.assertEqual(s['photo'], {'lined_up': True, 'sized': True, 'shaped': False, 'grass': 0.72})
        # Unknown sources dropped; a photo never lined up counts as no photo; odd grass values cleaned
        odd = S.parse({'items': [{'kind': 'keep', 'x': 1, 'z': 1, 'r': 1, 'src': 'gemini'}],
                       'photo': {'lined_up': 'yes', 'grass': 3}}, 10, 12)
        self.assertNotIn('src', odd['items'][0])
        self.assertNotIn('photo', odd)
        self.assertEqual(S.parse({'photo': {'lined_up': True, 'grass': 'lots'}}, 10, 12)['photo']['grass'], None)
        self.assertEqual(S.parse({'photo': {'lined_up': True, 'grass': 7}}, 10, 12)['photo']['grass'], 1.0)

    def test_photo_facts_say_what_the_photo_did(self):
        from apps.library import site_survey as S
        s = S.parse(self.PHOTO_SURVEY, 10, 12)
        facts = S.photo_facts(s, new_lawn=False)
        self.assertEqual(facts, [
            'used the yard size your photo measured',
            'kept clear the patio and path we found in it',
            'planted around the 1 tree or plant you marked on it',
            'kept your existing lawn (about 72% of your yard looks like grass)',
        ])
        # New grass laid: the lawn isn't claimed; no photo: nothing at all
        self.assertNotIn('lawn', ' '.join(S.photo_facts(s, new_lawn=True)))
        self.assertEqual(S.photo_facts(S.parse({'items': self.PHOTO_SURVEY['items']}, 10, 12)), [])
        self.assertIsNone(S.photo_note(S.parse(None, 10, 12)))
        self.assertTrue(S.photo_note(s, new_lawn=False).startswith('Based on your yard photo, we used the yard size'))

    def test_designs_report_their_photo_basis(self):
        r = self.client.post(self.url, {**self.valid, 'site_survey': self.PHOTO_SURVEY, 'lawn': 'keep'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn('kept clear the patio and path we found in it', r.data['photo_basis'])
        self.assertTrue(any('existing lawn' in f for f in r.data['photo_basis']), r.data['photo_basis'])
        # The found patio is kept clear like any marked area
        for d in r.data['designs']:
            for p in d['plants']:
                if not p.get('is_existing'):
                    self.assertFalse(0 <= p['x'] <= 3 and 8 <= p['z'] <= 12, (d['design_name'], p))
        # No photo: no basis
        plain = self.client.post(self.url, self.valid, format='json')
        self.assertEqual(plain.data['photo_basis'], [])

    def test_proposal_says_what_came_from_the_photo(self):
        from apps.library.proposal import _photo_note
        dims = {'siteSurvey': self.PHOTO_SURVEY, 'gardenPlan': {'newLawn': False}}
        note = _photo_note(dims, 10, 12)
        self.assertTrue(note.startswith('Based on your yard photo, we'), note)
        self.assertIn('existing lawn', note)
        self.assertNotIn('existing lawn', _photo_note({'siteSurvey': self.PHOTO_SURVEY}, 10, 12))   # new grass
        self.assertIsNone(_photo_note({}, 10, 12))
        self.assertIsNone(_photo_note({'siteSurvey': 'not json'}, 10, 12))   # never breaks the proposal


class PhotoObjectsTests(APITestCase):
    """POST /api/photo-objects/: the AI's look at the yard photo (boxes on the picture), cached per photo, within
    the daily photo-scan limit, and never a dead end when the AI is out."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        keys = patch.dict(os.environ, {'GOOGLE_API_KEY': '', 'GEMINI_API_KEY': 'test_api_key', 'AI_MODE': 'auto'})
        keys.start()
        self.addCleanup(keys.stop)
        self.user = User.objects.create_user(username='photouser', password='pw')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.user).access_token}')
        self.url = reverse('photo-objects')

    def _jpeg(self, colour=(90, 140, 60)):
        import io
        from PIL import Image
        out = io.BytesIO()
        Image.new('RGB', (320, 240), colour).save(out, 'JPEG')
        out.seek(0)
        out.name = 'yard.jpg'
        return out

    def _answer(self, text):
        response = MagicMock()
        response.text = text
        return response

    def test_clean_objects_keeps_only_good_entries(self):
        from apps.library.utils import clean_objects
        objects = clean_objects([
            {'kind': 'tree', 'label': 'mango   tree', 'box_2d': [100, 600, 700, 900]},
            {'kind': 'paving', 'label': 'Patio', 'box_2d': [650, 200, 900, 1200]},    # clamped to the picture
            {'kind': 'house', 'label': 'House', 'box_2d': [0, 0, 500, 500]},          # not a kind we plan around
            {'kind': 'shrub', 'label': 'Bush', 'box_2d': [10, 10, 12, 400]},          # too thin to be real
            {'kind': 'utility', 'label': 'Meter', 'box_2d': 'nowhere'},
            'junk',
        ])
        self.assertEqual(objects, [
            {'kind': 'tree', 'label': 'Mango tree', 'box': [100, 600, 700, 900]},
            {'kind': 'paving', 'label': 'Patio', 'box': [650, 200, 900, 1000]},
        ])

    @patch('google.genai.Client')
    def test_scan_returns_boxes_and_the_same_photo_is_free(self, client_class):
        client_class.return_value.models.generate_content.return_value = self._answer(
            '[{"kind": "tree", "label": "Mango tree", "box_2d": [100, 600, 700, 900]}]')
        r = self.client.post(self.url, {'image': self._jpeg()}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, {'status': 'ok', 'objects': [{'kind': 'tree', 'label': 'Mango tree', 'box': [100, 600, 700, 900]}]})
        again = self.client.post(self.url, {'image': self._jpeg()}, format='multipart')
        self.assertEqual(again.data['objects'], r.data['objects'])
        self.assertEqual(client_class.return_value.models.generate_content.call_count, 1)   # cached: no second call

    @patch('google.genai.Client')
    def test_out_of_quota_or_no_ai_is_never_an_error(self, client_class):
        from apps.library.garden_ai import ZoneScanThrottle, breaker_open
        client_class.return_value.models.generate_content.side_effect = Exception('429 RESOURCE_EXHAUSTED PerDay')
        r = self.client.post(self.url, {'image': self._jpeg()}, format='multipart')
        self.assertEqual(r.data, {'status': 'quota', 'objects': []})
        self.assertTrue(breaker_open())                     # paused: the next photo doesn't wait on Gemini
        r = self.client.post(self.url, {'image': self._jpeg((10, 10, 10))}, format='multipart')
        self.assertEqual(r.data['status'], 'unavailable')
        # The customer's daily photo scans used up
        from django.core.cache import cache
        cache.clear()
        with patch.object(ZoneScanThrottle, 'get_rate', return_value='1/day'):
            ZoneScanThrottle.rate, ZoneScanThrottle.num_requests = None, None
            client_class.return_value.models.generate_content.side_effect = None
            client_class.return_value.models.generate_content.return_value = self._answer('[]')
            self.assertEqual(self.client.post(self.url, {'image': self._jpeg((1, 2, 3))}, format='multipart').data['status'], 'ok')
            self.assertEqual(self.client.post(self.url, {'image': self._jpeg((4, 5, 6))}, format='multipart').data['status'], 'quota')
        ZoneScanThrottle.rate, ZoneScanThrottle.num_requests = None, None
        with patch.dict(os.environ, {'AI_MODE': 'engine_only'}):
            self.assertEqual(self.client.post(self.url, {'image': self._jpeg((7, 8, 9))}, format='multipart').data['status'], 'unavailable')

    def test_needs_a_signed_in_customer_and_a_real_photo(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        bad = self.client.post(self.url, {'image': SimpleUploadedFile('x.jpg', b'%PDF-1.4 not a photo', content_type='image/jpeg')},
                               format='multipart')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.client.post(self.url, {}, format='multipart').status_code, 400)
        self.client.credentials()
        self.assertEqual(self.client.post(self.url, {'image': self._jpeg()}, format='multipart').status_code, 401)

    def test_trees_found_in_the_photo_are_reported(self):
        from apps.library import site_survey as S
        s = S.parse({'items': [{'kind': 'keep', 'x': 8, 'z': 2.5, 'r': 2, 'label': 'Mango tree', 'src': 'found'},
                               {'kind': 'clear', 'x0': 0, 'z0': 8, 'x1': 3, 'z1': 12, 'label': 'Shed', 'src': 'found'}],
                     'photo': {'lined_up': True}}, 10, 12)
        self.assertEqual(S.photo_facts(s), ['kept clear the shed we found in it', 'planted around the mango tree we found in it'])


class SiteSurveyEngineTests(APITestCase):
    """Phase 2: the engine plans around the marks: paths from gates, screens, low views, the house setback."""

    setUp = designer_setup

    def _designs(self, items):
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [], 'site_survey': {'items': items}}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        return r.data['designs']

    def _specs(self):
        from apps.library import layout_engine as E
        from apps.library.models import InventoryItem
        return {s.id: s for s in E.specs_from_inventory(InventoryItem.objects.all())}

    def test_a_side_gate_gets_a_clear_path_to_the_lawn(self):
        from apps.library import layout_engine as E
        specs = self._specs()
        for d in self._designs([{'kind': 'entry', 'x': 10, 'z': 9, 'edge': 'right'}]):
            plan = E.GardenPlan.from_dict(d['garden_plan'])
            self.assertTrue(plan.paths, d['design_name'])
            x0, x1, z0, z1 = plan.paths[0]
            self.assertAlmostEqual(x1, 10.0)                       # starts at the gate's fence…
            self.assertTrue(z0 <= 9 <= z1)                         # …at the gate
            for p in d['plants']:
                if not p.get('is_existing'):
                    self.assertFalse(plan.on_walk(specs[str(p['plant_id'])], p['x'], p['z']), (d['design_name'], p))
            self.assertTrue(any('path from your gate' in n for n in d['adjustments']), d['adjustments'])

    def test_a_front_door_moves_the_entry(self):
        from apps.library import layout_engine as E
        d = self._designs([{'kind': 'entry', 'x': 2.5, 'z': 12, 'edge': 'front'}])[0]   # Symmetrical
        plan = E.GardenPlan.from_dict(d['garden_plan'])
        self.assertIsNone(plan.entry)                               # not the default middle gap…
        x0, x1, z0, z1 = plan.paths[0]
        self.assertTrue(x0 <= 2.5 <= x1 and z1 == 12.0)            # …a path from the door

    def test_a_screen_plants_a_tall_row_along_the_back_fence(self):
        specs = self._specs()
        for d in self._designs([{'kind': 'screen', 'edge': 'back', 'a': 1, 'b': 9}]):
            row = [p for p in d['plants'] if not p.get('is_existing') and p['z'] <= 2.2
                   and specs[str(p['plant_id'])].layer in ('tall', 'mid') and 1 <= p['x'] <= 9]
            self.assertGreaterEqual(len(row), 2, d['design_name'])
            self.assertTrue(any('Screened the back fence' in n for n in d['adjustments']), d['adjustments'])

    def test_a_view_keeps_only_low_plants_and_nothing_crowds_the_house(self):
        from apps.library import layout_engine as E
        specs = self._specs()
        view = (3, 5, 7, 9)   # x0, z0, x1, z1
        for d in self._designs([{'kind': 'view', 'x0': view[0], 'z0': view[1], 'x1': view[2], 'z1': view[3]}]):
            for p in d['plants']:
                if p.get('is_existing'):
                    continue
                spec = specs[str(p['plant_id'])]
                if view[0] <= p['x'] <= view[2] and view[1] <= p['z'] <= view[3]:
                    self.assertEqual(spec.layer, 'low', (d['design_name'], p))
                self.assertLessEqual(p['z'], 12 - E.HOUSE_SETBACK + 1e-6, (d['design_name'], p))

    def test_review_explains_the_new_rules(self):
        from apps.library import layout_engine as E
        specs = list(self._specs().values())
        palm = next(s for s in specs if s.layer == 'tall')
        site = E.Site(10, 12, rules=E.SiteRules(views=((0, 0, 10, 12),)))
        kinds = {n['kind'] for n in E.review([{'plant_id': palm.id, 'x': 5, 'z': 11.8}], specs, site)}
        self.assertTrue({'house', 'view'} <= kinds, kinds)


class PoolTests(APITestCase):
    """A swimming pool the customer already has ("Mark your yard" → Pool): we landscape round it, never build one.
    Its deck stays clear, trees and running roots keep back from the water, palms may stand closer."""

    def setUp(self):
        designer_setup(self)
        from apps.library.models import InventoryItem
        InventoryItem.objects.filter(id=3).update(plant_form='palm')   # Palm Tree: a palm; Oak Tree stays a tree
        self.pool = {'kind': 'pool', 'x0': 3, 'z0': 4, 'x1': 7, 'z1': 8, 'shape': 'rect', 'deck': 1.2}

    def _specs(self):
        from apps.library import layout_engine as E
        from apps.library.models import InventoryItem
        return {s.id: s for s in E.specs_from_inventory(InventoryItem.objects.all())}

    def test_parse_cleans_a_pool(self):
        from apps.library import site_survey as S
        s = S.parse({'items': [{'kind': 'pool', 'x0': 7, 'z0': 9, 'x1': 2, 'z1': 3},                   # no shape or deck
                               {'kind': 'pool', 'x0': 0, 'z0': 0, 'x1': 3, 'z1': 2, 'shape': 'kidney', 'deck': 9}]}, 10, 12)
        a, b = s['items']
        self.assertEqual((a['x0'], a['z0'], a['x1'], a['z1'], a['shape'], a['deck']), (2.0, 3.0, 7.0, 9.0, 'rect', S.POOL_DECK_DEFAULT))
        self.assertEqual((b['shape'], b['deck']), ('rect', 3.0))                                       # unknown shape, deck capped
        with self.assertRaises(S.SurveyError):
            S.parse({'items': [{'kind': 'pool', 'x0': 1, 'z0': 1, 'x1': 1.5, 'z1': 5}]}, 10, 12)       # too narrow for a pool
        # The pool and its deck are hard ground, clipped to the lot
        self.assertEqual(S.hard_ground(s, 10, 12)[1], (0.0, 0.0, 6.0, 5.0))
        self.assertAlmostEqual(S.hard_area({'items': [{'kind': 'pool', 'x0': 3, 'z0': 4, 'x1': 7, 'z1': 8, 'deck': 1}]}, 10, 12), 36)

    def test_the_rules_round_the_water(self):
        from apps.library import layout_engine as E
        specs = self._specs()
        oak, palm, fern = specs['1'], specs['3'], specs['2']
        bamboo = E.PlantSpec('9', 'Bamboo', 100, 5, 1.0, 0.8, is_invasive=True)
        site = E.Site(10, 12, rules=E.SiteRules(pools=((3, 4, 7, 8, 'rect'),)))
        gap = max(E.POOL_TREE_GAP, oak.spacing / 2)
        self.assertTrue(site.near_pool(oak, 5, 8 + gap - 0.1))
        self.assertFalse(site.near_pool(oak, 5, 8 + gap + 0.1))
        self.assertTrue(site.near_pool(bamboo, 5, 9.5))                    # running roots, whatever the height
        self.assertFalse(site.near_pool(fern, 5, 8.3))                     # small plants: only the deck applies
        palm_gap = max(E.POOL_PALM_GAP, palm.spacing / 2)                  # a palm: its crown just off the water
        self.assertLess(palm_gap, gap)
        self.assertFalse(site.near_pool(palm, 5, 8 + palm_gap + 0.05))
        self.assertTrue(site.near_pool(palm, 5, 8 + palm_gap - 0.05))
        # A round pool is an oval in its box: its box's corner is further from the water than its side
        self.assertAlmostEqual(E.pool_edge_dist((3, 4, 7, 8, 'round'), 5, 10), 2.0, places=2)
        self.assertAlmostEqual(E.pool_edge_dist((3, 4, 7, 8, 'round'), 7, 8), 2 * 2 ** 0.5 - 2, places=2)
        self.assertEqual(E.pool_edge_dist((3, 4, 7, 8, 'round'), 5, 6), 0.0)
        notes = E.review([{'plant_id': oak.id, 'x': 5, 'z': 9.5}], list(specs.values()), site)
        self.assertIn('pool', {n['kind'] for n in notes}, notes)
        self.assertIn('Too close to the pool', [n for n in notes if n['kind'] == 'pool'][0]['short'][0])

    def test_designs_keep_the_deck_clear_and_trees_back(self):
        from apps.library import layout_engine as E, site_survey as S
        specs = self._specs()
        survey = {'items': [self.pool]}
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [], 'site_survey': survey}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        site = E.Site(10, 12, rules=S.rules(S.parse(survey, 10, 12), 10, 12))
        for d in r.data['designs']:
            planted = [p for p in d['plants'] if not p.get('is_existing')]
            self.assertTrue(planted, d['design_name'])
            for p in planted:
                spec = specs[str(p['plant_id'])]
                self.assertFalse(1.8 <= p['x'] <= 8.2 and 2.8 <= p['z'] <= 9.2, (d['design_name'], p))   # not on the pool or deck
                self.assertFalse(site.near_pool(spec, p['x'], p['z']), (d['design_name'], p))
            self.assertTrue(any('1.2 m deck round your pool' in n for n in d['adjustments']), d['adjustments'])
            if d['garden_plan'].get('lawn_area') is not None:   # the lawn isn't priced over the pool
                self.assertLessEqual(d['garden_plan']['lawn_area'], 120 - 6.4 * 6.4 + 0.1, d['design_name'])
        self.assertEqual(r.data['site_survey']['items'][0]['kind'], 'pool')

    # ── Phase 2: the office's "beside a pool", the pump and filter, the walk from the house, deck lights ──
    def test_the_office_says_which_plants_suit_a_pool(self):
        from dataclasses import replace
        from io import StringIO
        from django.core.management import call_command
        from apps.library import layout_engine as E
        from apps.library.models import InventoryItem, StaffProfile
        specs = self._specs()
        oak, fern, rose = specs['1'], specs['2'], specs['4']
        self.assertEqual(E.pool_setback(rose), 0.0)                                       # a low plant: only the deck
        self.assertEqual(E.pool_setback(replace(rose, near_pool='keep_away')), E.POOL_TREE_GAP)   # litter: 3 m
        self.assertEqual(E.pool_setback(replace(oak, near_pool='ok')), max(E.POOL_PALM_GAP, oak.spacing / 2))
        self.assertEqual(E.pool_setback(replace(fern, near_pool='ok')), 0.0)
        site = E.Site(10, 12, rules=E.SiteRules(pools=((3, 4, 7, 8, 'rect', 1.2),)))
        notes = E.review([{'plant_id': '4', 'x': 5, 'z': 9.6}], [replace(rose, near_pool='keep_away')], site)
        self.assertIn('drops leaves or flowers', [n for n in notes if n['kind'] == 'pool'][0]['message'])
        # The Inventory form: set and cleared by the office; only for plants
        office = User.objects.create_user(username='pooloffice', password='pw', is_staff=True)
        StaffProfile.objects.create(user=office, role='OFFICE_ADMIN')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(office).access_token}')
        r = self.client.patch('/api/inventory/4/', {'near_pool': 'keep_away'}, format='multipart')
        self.assertEqual((r.status_code, r.data.get('near_pool')), (200, 'keep_away'), r.data)
        self.assertEqual(self.client.patch('/api/inventory/4/', {'near_pool': 'maybe'}, format='multipart').status_code, 400)
        bench = InventoryItem.objects.create(name='Bench', category='furniture', unit_price=3000, stock_quantity=2)
        r = self.client.patch(f'/api/inventory/{bench.id}/', {'near_pool': 'ok'}, format='multipart')
        self.assertEqual((r.status_code, r.data.get('near_pool')), (200, ''), r.data)
        # The sample values fill only what's empty
        hib = InventoryItem.objects.create(name='Hibiscus', category='plant', unit_price=150, stock_quantity=3)
        palm = InventoryItem.objects.create(name='Christmas Palm', category='plant', unit_price=900, stock_quantity=3,
                                            near_pool='keep_away')
        call_command('load_sample_prices', stdout=StringIO())
        hib.refresh_from_db(); palm.refresh_from_db()
        self.assertEqual((hib.near_pool, palm.near_pool), ('keep_away', 'keep_away'))

    def test_the_pump_is_screened_but_left_open_to_service(self):
        from apps.library import layout_engine as E, site_survey as S
        pump = {'kind': 'pump', 'x': 9.6, 'z': 6}   # against the right wall, the pool to its left
        survey = S.parse({'items': [self.pool, pump]}, 10, 12)
        item = survey['items'][1]
        self.assertEqual((item['x'], item['z']), (9.5, 6.0))                     # the pad kept inside the lot
        self.assertEqual(S.pump_sides(item, survey, 10, 12), ('left', ('back', 'front')))
        self.assertIn((9.0, 5.5, 10.0, 6.5), S.hard_ground(survey, 10, 12))   # the pad
        rules = S.rules(survey, 10, 12)
        self.assertIn((8.4, 5.5, 9.0, 6.5), [tuple(round(v, 3) for v in c) for c in rules.clear])   # the service side
        self.assertEqual(rules.pumps, ((9.0, 5.5, 10.0, 6.5, ('back', 'front')),))
        site = E.Site(10, 12, rules=rules)
        specs = self._specs()
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [], 'site_survey': {'items': [self.pool, pump]}},
                             format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            planted = [p for p in d['plants'] if not p.get('is_existing')]
            for p in planted:
                self.assertTrue(site.is_clear(specs[str(p['plant_id'])], p['x'], p['z']), (d['design_name'], p))
            screen = [p for p in planted if 8.5 <= p['x'] <= 10 and (4.0 <= p['z'] < 5.5 or 6.5 < p['z'] <= 8.0)]
            self.assertTrue(screen, d['design_name'])
            self.assertTrue(any('Hid your pool pump' in n for n in d['adjustments']), d['adjustments'])
            self.assertTrue(any('pool pump room to service it' in n for n in d['adjustments']), d['adjustments'])

    def test_a_walk_from_the_house_to_the_pool_and_lights_round_the_deck(self):
        from apps.library import layout_engine as E, site_survey as S
        specs = list(self._specs().values())
        survey = S.parse({'items': [self.pool, {'kind': 'entry', 'x': 8.5, 'z': 12, 'edge': 'front'}]}, 10, 12)
        site = E.Site(10, 12, rules=S.rules(survey, 10, 12))
        plan = E.garden_plan('Symmetrical', site, specs)
        # The door is right of the deck (1.8..8.2 m): in from the house, then along the deck's house side
        self.assertIn((8.0, 9.0, 9.2, 12.0), plan.paths)
        self.assertTrue(any(x0 < 8.2 and x1 >= 8.5 and z0 == 9.2 for x0, x1, z0, z1 in plan.paths), plan.paths)
        # No pool, or a deck that already reaches the house: no walk to it
        self.assertEqual(E._pool_walks(plan, E.Site(10, 12)), ())
        far = E.Site(10, 12, rules=E.SiteRules(pools=((3, 6, 7, 11.5, 'rect', 0.0),), entries=((5, 12, 'front'),)))
        self.assertEqual(E._pool_walks(plan, far), ())
        light = E.PlantSpec('62', 'Path light', 400, 40, 0.3, E.LIGHT_SPACING, kind='light')
        spots = E._light_spots(E.Layout(site, specs + [light], plan), light)
        deck = E.pool_deck_box(site.rules.pools[0], 10, 12)
        off = light.spacing / 2 + 0.1
        self.assertTrue(any(abs(z - (deck[2] - off)) < 1e-6 and deck[0] <= x <= deck[1] for x, z in spots), spots)

    def test_the_pool_is_framed_and_the_house_side_left_open(self):
        from apps.library import layout_engine as E, site_survey as S
        specs = self._specs()
        survey = {'items': [self.pool]}   # water 3..7 × 4..8, deck 1.2: deck 1.8..8.2 × 2.8..9.2 in a 10 × 12 yard
        rules = S.rules(S.parse(survey, 10, 12), 10, 12)
        site = E.Site(10, 12, rules=rules)
        self.assertEqual(E.max_beds_share(site), E.POOL_GARDEN_MAX_BEDS)
        self.assertEqual(E.max_beds_share(E.Site(10, 12)), E.LAWN_GARDEN_MAX_BEDS)
        fern = specs['2']
        self.assertTrue(site.by_pool(fern, 5, 2.0))      # behind the deck: the frame's bed
        self.assertTrue(site.by_pool(fern, 1.0, 6))      # beside it
        self.assertFalse(site.by_pool(fern, 5, 10.5))    # between the deck and the house: kept open
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [], 'site_survey': survey}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            planted = [p for p in d['plants'] if not p.get('is_existing')]
            framing = [p for p in planted if site.by_pool(specs[str(p['plant_id'])], p['x'], p['z'])]
            self.assertGreaterEqual(len(framing), 2, d['design_name'])
            self.assertTrue(any('Framed your pool' in n for n in d['adjustments']), (d['design_name'], d['adjustments']))
            for p in planted:   # nothing that blocks the house's view of the water (low edging is fine)
                if specs[str(p['plant_id'])].layer != 'low':
                    self.assertFalse(1.8 <= p['x'] <= 8.2 and p['z'] > 9.2, (d['design_name'], p))

    def test_a_shared_design_shows_the_pool(self):
        from apps.library import share
        site = share._public_site({'items': [{**self.pool, 'shape': 'round', 'deck': 7, 'label': 'x'},
                                             {'kind': 'pump', 'x': 1, 'z': 2, 'label': 'secret'}]})
        self.assertEqual(site['items'], [{'kind': 'pool', 'x0': 3.0, 'z0': 4.0, 'x1': 7.0, 'z1': 8.0, 'shape': 'round', 'deck': 3.0},
                                         {'kind': 'pump', 'x': 1.0, 'z': 2.0}])


class SunMapTests(APITestCase):
    """Phase 3: sun and shade per spot, from which way the yard faces, the house, walls and kept trees."""

    setUp = designer_setup

    def test_the_house_shades_the_yard_only_when_the_sun_is_behind_it(self):
        from apps.library import sun_map as S
        # Back of the yard faces north: the house is south of it, between the yard and the (mostly southern) sun
        north = S.hours_grid(10.0, 10.0, 0.0, S.HOUSE_HEIGHTS['two'])
        south = S.hours_grid(10.0, 10.0, 180.0, S.HOUSE_HEIGHTS['two'])
        by_house = lambda g: sum(g[-1]) / len(g[-1])   # noqa: E731  the row next to the house
        self.assertLess(by_house(north), S.SHADE_H)
        self.assertGreater(by_house(south), S.FULL_SUN_H)
        # No house: nothing on that side shades the yard
        self.assertGreater(by_house(S.hours_grid(10.0, 10.0, 0.0, 0.0)), by_house(north) + 2)
        # A kept tree shades the ground under it
        tree = S.hours_grid(10.0, 10.0, 180.0, 0.0, ((5.0, 5.0, 2.5),))
        self.assertLess(tree[10][10], S.hours_grid(10.0, 10.0, 180.0, 0.0)[10][10] - 1)

    def test_the_sun_map_endpoint(self):
        self.client.credentials()   # works before signing in
        r = self.client.post('/api/sun-map/', {'lot_width': 8, 'lot_length': 10,
                                               'site_survey': {'items': [], 'sun': {'facing': 0, 'house': 'one'}}}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(len(r.data['hours']), r.data['grid'])
        self.assertAlmostEqual(sum(r.data['summary'].values()), 1.0, places=1)
        r = self.client.post('/api/sun-map/', {'lot_width': 8, 'lot_length': 10, 'site_survey': {'items': []}}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_designs_put_each_plant_in_the_light_it_needs(self):
        from apps.library import layout_engine as E, site_survey as S
        from apps.library.models import InventoryItem
        survey = {'items': [], 'sun': {'facing': 0, 'house': 'two'}}   # deep shade along the house
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [], 'site_survey': survey}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        lot_w, lot_l = float(self.valid['lot_width']), float(self.valid['lot_length'])
        site = E.Site(lot_w, lot_l, rules=S.rules(S.parse(survey, lot_w, lot_l), lot_w, lot_l))
        specs = {s.id: s for s in E.specs_from_inventory(InventoryItem.objects.all())}
        for d in r.data['designs']:
            for p in d['plants']:
                if not p.get('is_existing'):
                    self.assertTrue(E.sun_suits(specs[str(p['plant_id'])], p['x'], p['z'], site, d['plants'], specs),
                                    (d['design_name'], p, site.sun_hours(p['x'], p['z'])))
            self.assertTrue(any('Sun and shade worked out' in n for n in d['adjustments']), d['adjustments'])

    def test_review_says_when_a_plant_is_in_the_wrong_light(self):
        from apps.library import layout_engine as E, sun_map as S
        from apps.library.models import InventoryItem
        sunny = next(s for s in E.specs_from_inventory(InventoryItem.objects.all()) if s.is_plant and s.sunlight == 'full_sun')
        site = E.Site(10, 10, rules=E.SiteRules(sun=S.hours_grid(10.0, 10.0, 0.0, S.HOUSE_HEIGHTS['two'])))
        notes = E.review([{'plant_id': sunny.id, 'x': 5, 'z': 9.2}], [sunny], site)
        self.assertIn('sun', {n['kind'] for n in notes}, notes)


class YardShapeTests(APITestCase):
    """Part 1 of shaped yards: the customer's own outline (L-shape, narrower at the back, cut corner…)."""

    setUp = designer_setup
    # 10 × 12 lot; the house takes the front-right corner (4 m × 5 m): the yard is an L around it
    L_SHAPE = [{'x': 0, 'z': 0}, {'x': 10, 'z': 0}, {'x': 10, 'z': 7, 'house': True}, {'x': 6, 'z': 7, 'house': True},
               {'x': 6, 'z': 12, 'house': True}, {'x': 0, 'z': 12}]

    def test_outlines_are_checked(self):
        from apps.library import lot_shape as S
        self.assertIsNone(S.clean(None, 10, 12))
        self.assertIsNone(S.clean([[0, 0], [10, 0], [10, 12], [0, 12]], 10, 12))       # just the box
        pts, house = S.clean([[0, 0], [10, 0], [7, 12], [3, 12]], 10, 12)               # narrower at the house
        self.assertEqual(house, (False, False, True, False))                          # z = L side by default
        with self.assertRaises(S.ShapeError):
            S.clean([[0, 0], [10, 12], [10, 0], [0, 12]], 10, 12)                      # sides cross
        with self.assertRaises(S.ShapeError):
            S.clean([[0, 0], [1, 0], [0, 1]], 10, 12)                                  # too small
        self.assertEqual(S.area([(0, 0), (10, 0), (10, 7), (6, 7), (6, 12), (0, 12)]), 100.0)

    def test_designs_stay_inside_the_shape_and_off_the_house_walls(self):
        from apps.library import layout_engine as E, site_survey as SS
        from apps.library.models import InventoryItem
        survey = {'items': [], 'outline': self.L_SHAPE}
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [], 'site_survey': survey}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        site = E.Site(10, 12, rules=SS.rules(SS.parse(survey, 10, 12), 10, 12))
        self.assertEqual(site.area, 100.0)
        specs = {s.id: s for s in E.specs_from_inventory(InventoryItem.objects.all())}
        for d in r.data['designs']:
            plants = [p for p in d['plants'] if not p.get('is_existing')]
            self.assertTrue(plants, d['design_name'])
            for p in plants:
                spec = specs[str(p['plant_id'])]
                self.assertTrue(site.in_bounds(spec, p['x'], p['z']), (d['design_name'], p))
                self.assertFalse(site.near_house(spec, p['x'], p['z']), (d['design_name'], p))
            plan = E.GardenPlan.from_dict(d['garden_plan'])
            self.assertEqual(len(plan.outline), 6)                                    # the views get the shape
            if plan.lawn:
                for x, z in ((plan.lawn[1], plan.lawn[3]), (plan.lawn[2], plan.lawn[4])) if plan.lawn[0] == 'rect' else ():
                    self.assertTrue(site.inside(x, z), (d['design_name'], plan.lawn))
            self.assertTrue(any("your yard's own shape" in n for n in d['adjustments']), d['adjustments'])

    def test_price_uses_the_real_area(self):
        from unittest import mock
        from apps.library import garden_ai
        with mock.patch.object(garden_ai, 'project_estimate', wraps=garden_ai.project_estimate) as est:
            r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [],
                                            'site_survey': {'items': [], 'outline': self.L_SHAPE}}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(est.called)
        self.assertEqual({c.args[2] for c in est.call_args_list}, {100.0})     # not the 10 × 12 = 120 m² box

    def test_sun_map_leaves_out_what_is_outside(self):
        from apps.library import sun_map as M
        rows = M.hours_grid(10.0, 12.0, 180.0, 6.5, (), 20, ((0, 0), (10, 0), (10, 7), (6, 7), (6, 12), (0, 12)),
                            (((10, 7), (6, 7)), ((6, 7), (6, 12))))
        self.assertIsNone(rows[19][19])          # front right: the house
        self.assertIsNotNone(rows[19][0])
        # The house's back wall (z = 7) shades the yard behind it when the sun comes from the house side
        # (back of the yard faces north: the sun is mostly in the south, behind the house)
        shape = ((0, 0), (10, 0), (10, 7), (6, 7), (6, 12), (0, 12))
        walls = (((10, 7), (6, 7)), ((6, 7), (6, 12)))
        tall = M.hours_grid(10.0, 12.0, 0.0, 6.5, (), 20, shape, walls)
        none = M.hours_grid(10.0, 12.0, 0.0, 0.0, (), 20, shape, walls)
        self.assertLess(tall[10][16], none[10][16] - 1)    # x 8.25, z 6.3: just behind the house
