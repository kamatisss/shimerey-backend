"""The rate card and project estimates."""
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
from apps.library.models import InventoryItem


class PricingTests(APITestCase):
    """Rate card: transparent estimate lines, admin-only edits, sample-rate flag."""

    def setUp(self):
        from apps.library.models import InventoryItem, StaffProfile
        self.palm = InventoryItem.objects.create(name='Palm', category='plant', unit_price=1000, stock_quantity=5, real_world_size=5)
        self.fern = InventoryItem.objects.create(name='Fern', category='plant', unit_price=100, stock_quantity=50, real_world_size=0.5)
        self.bench = InventoryItem.objects.create(name='Bench', category='furniture', unit_price=3000, stock_quantity=3)
        self.admin = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.admin, role='OFFICE_ADMIN')

    def test_specimen_size_is_its_own_line(self):
        """A specimen-size plant (bigger stock): its own price and line, labour by its bigger size, installed only."""
        self.fern.specimen_price, self.fern.specimen_height = 400, 1.5
        self.fern.save()
        items = [{'product_id': self.fern.id, 'quantity': 3}, {'product_id': self.fern.id, 'quantity': 1, 'size': 'specimen'}]
        r = self.client.post('/api/pricing/estimate/', {'area_sqm': 50, 'items': items}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        lines = {l['key']: l['amount'] for l in r.data['lines']}
        self.assertEqual(lines['plants'], 3 * 100 + 400)
        self.assertEqual(lines['labour'], 3 * 40 + 120)   # the 1.5 m specimen is planted at the mid rate
        rows = {(row['name'], row.get('size', '')): row for row in r.data['plant_breakdown']}
        self.assertEqual(rows[('Fern', '')]['quantity'], 3)
        self.assertEqual(rows[('Fern — specimen size', 'specimen')]['unit_price'], 400)
        # Plants only: specimens are planted by our crew, so all are the standard size
        r = self.client.post('/api/pricing/estimate/', {'area_sqm': 50, 'items': items, 'install': False}, format='json')
        self.assertEqual(r.data['plant_cost'], 4 * 100)
        self.assertEqual([row['quantity'] for row in r.data['plant_breakdown']], [4])
        # A plant that doesn't offer the size: priced as standard
        r = self.client.post('/api/pricing/estimate/', {'area_sqm': 50, 'items': [
            {'product_id': self.palm.id, 'quantity': 1, 'size': 'specimen'}]}, format='json')
        self.assertEqual(r.data['plant_cost'], 1000)
        self.assertNotIn('size', r.data['plant_breakdown'][0])

    def test_estimate_lines_with_sample_rates(self):
        r = self.client.post('/api/pricing/estimate/', {'area_sqm': 50, 'items': [
            {'product_id': self.palm.id, 'quantity': 2}, {'product_id': self.fern.id, 'quantity': 10},
            {'product_id': self.bench.id, 'quantity': 1}]}, format='json')
        self.assertEqual(r.status_code, 200)
        lines = {l['key']: l['amount'] for l in r.data['lines']}
        self.assertEqual(lines['plants'], 2 * 1000 + 10 * 100 + 3000)
        self.assertEqual(lines['labour'], 2 * 350 + 10 * 40 + 100)   # tall, low, other
        self.assertEqual(lines['site_prep'], 50 * 150)
        self.assertEqual(lines['materials'], 50 * 120)
        self.assertEqual(lines['mobilization'], 1500)
        subtotal = 6000 + 1200 + 7500 + 6000 + 1500
        self.assertEqual(lines['design_fee'], round(subtotal * 0.10))
        self.assertNotIn('vat', lines)                                # not VAT-registered by default
        self.assertEqual(r.data['total'], sum(lines.values()))
        self.assertLess(r.data['low'], r.data['total'])
        self.assertGreater(r.data['high'], r.data['total'])
        self.assertTrue(r.data['is_sample_rates'])

    def test_minimum_charge_and_vat(self):
        from apps.library.models import PricingSettings
        ps = PricingSettings.current()
        ps.vat_registered = True
        ps.save()
        r = self.client.post('/api/pricing/estimate/', {'area_sqm': 1, 'items': [{'product_id': self.fern.id, 'quantity': 1}]}, format='json')
        lines = {l['key']: l['amount'] for l in r.data['lines']}
        self.assertIn('minimum', lines)
        self.assertEqual(lines['vat'], 1800)                          # 12% of the ₱15,000 minimum
        self.assertEqual(r.data['total'], 16800)

    def test_only_office_admins_edit_rates_and_sample_flag_clears(self):
        self.assertEqual(self.client.get('/api/pricing/').status_code, 200)
        self.assertIn(self.client.patch('/api/pricing/', {'planting_tall': 1}, format='json').status_code, (401, 403))
        customer = User.objects.create_user(username='cust', password='pw')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(customer).access_token}')
        self.assertEqual(self.client.patch('/api/pricing/', {'planting_tall': 1}, format='json').status_code, 403)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.admin).access_token}')
        bad = self.client.patch('/api/pricing/', {'design_fee_percent': 250, 'site_prep_per_sqm': -5}, format='json')
        self.assertEqual(set(bad.data), {'design_fee_percent', 'site_prep_per_sqm'})
        r = self.client.patch('/api/pricing/', {'planting_tall': '500', 'vat_registered': True}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['planting_tall'], 500.0)
        self.assertTrue(r.data['vat_registered'])
        self.assertFalse(r.data['is_sample'])

    def test_estimate_prices_plants_only_and_existing_garden_like_the_ai(self):
        """An edited AI design is re-priced on the same terms it was designed with."""
        items = [{'product_id': self.palm.id, 'quantity': 2}, {'product_id': self.fern.id, 'quantity': 10}]
        post = lambda **extra: self.client.post('/api/pricing/estimate/', {'area_sqm': 50, 'items': items, **extra}, format='json')  # noqa: E731
        plants_only = post(install=False)
        self.assertEqual(plants_only.status_code, 200)
        self.assertEqual({l['key'] for l in plants_only.data['lines']}, {'plants', 'delivery'})
        self.assertEqual(plants_only.data['plant_cost'], 2 * 1000 + 10 * 100)
        existing = post(scope='existing')
        keys = {l['key'] for l in existing.data['lines']}
        self.assertIn('compost', keys)
        self.assertNotIn('site_prep', keys)
        self.assertEqual(existing.data['scope'], 'existing')
        self.assertEqual(post(scope='makeover').data['total'], post().data['total'])
        self.assertEqual(post(scope='everything').status_code, 400)

    def test_bed_edging_is_its_own_line_only_while_offered(self):
        """Bed edging round a lawn garden's beds (an upgrade): metres × the office's rate, before the fee; 0 = not offered."""
        from apps.library.models import PricingSettings
        items = [{'product_id': self.fern.id, 'quantity': 10}]
        post = lambda **extra: self.client.post('/api/pricing/estimate/', {'area_sqm': 50, 'items': items, 'lawn_sqm': 30,  # noqa: E731
                                                                         **extra}, format='json')
        ps = PricingSettings.current()
        ps.edging_per_m = 0
        ps.save()
        plain = post()
        self.assertEqual(plain.status_code, 200)
        self.assertEqual(post(edging_m=20).data['total'], plain.data['total'])   # not offered: ignored
        ps.edging_per_m = 150
        ps.save()
        r = post(edging_m=20.04)
        line = next(l for l in r.data['lines'] if l['key'] == 'edging')
        self.assertEqual(line['amount'], 3000)
        self.assertIn('20 m', line['label'])
        self.assertGreater(r.data['total'], post().data['total'] + 3000)   # the design fee is on it too
        self.assertNotIn('edging', {l['key'] for l in post(edging_m=0).data['lines']})
        for bad in (-1, 'x', 99999):
            self.assertEqual(post(edging_m=bad).status_code, 400, bad)

    def test_estimate_validates_input(self):
        for body in ({'items': 'x'}, {'items': [{'product_id': 'a'}]}, {'items': [{'product_id': self.fern.id, 'quantity': -1}]},
                     {'items': [], 'area_sqm': -3}):
            self.assertEqual(self.client.post('/api/pricing/estimate/', body, format='json').status_code, 400, body)

    def test_quick_estimate_scales_with_yard_and_fullness(self):
        def quick(**params):
            r = self.client.get('/api/pricing/quick/', {'area_sqm': 100, 'fullness': 'balanced', **params})
            self.assertEqual(r.status_code, 200, r.data)
            return r.data
        balanced = quick()
        self.assertEqual(balanced['plant_count'], 40)                          # 0.4 plants/m²
        self.assertEqual({l['key'] for l in balanced['lines']} >= {'plants', 'labour', 'site_prep'}, True)
        self.assertNotIn(str(self.bench.id), {p['plant_id'] for p in balanced['plant_breakdown']})  # plants only
        self.assertLess(quick(fullness='light')['total'], balanced['total'])
        self.assertGreater(quick(fullness='full')['total'], balanced['total'])
        self.assertGreater(quick(area_sqm=200)['total'], balanced['total'])
        plants_only = quick(mode='plants')
        self.assertEqual({l['key'] for l in plants_only['lines']}, {'plants', 'delivery'})
        self.assertLess(plants_only['total'], balanced['total'])

    def test_quick_estimate_light_uses_cheaper_plants_and_skips_out_of_stock(self):
        from apps.library.models import InventoryItem
        InventoryItem.objects.create(name='Cheap fern', category='plant', unit_price=20, stock_quantity=9, real_world_size=0.4)
        gone = InventoryItem.objects.create(name='Sold out', category='plant', unit_price=50, stock_quantity=0, real_world_size=0.4)
        light = self.client.get('/api/pricing/quick/', {'area_sqm': 40, 'fullness': 'light'}).data
        names = {p['name'] for p in light['plant_breakdown']}
        self.assertIn('Cheap fern', names)
        self.assertNotIn('Fern', names)                                        # the dearer low plant is left out
        self.assertNotIn(gone.name, names)

    def test_quick_estimate_validates_input(self):
        for params in ({'area_sqm': 0}, {'area_sqm': 5000}, {'area_sqm': 'x'}, {'area_sqm': 50, 'fullness': 'huge'}):
            self.assertEqual(self.client.get('/api/pricing/quick/', params).status_code, 400, params)
        from apps.library.models import InventoryItem
        InventoryItem.objects.filter(category='plant').update(stock_quantity=0)
        self.assertEqual(self.client.get('/api/pricing/quick/', {'area_sqm': 50}).status_code, 404)
