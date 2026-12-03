"""AI Garden Designer, Studio and saved designs: layouts, edits, proposals, previews."""
import math
import os
from datetime import timedelta
from unittest.mock import patch, MagicMock
from rest_framework import status
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
import io
import tempfile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from apps.library.models import InventoryItem, UploadedModel
from .helpers import QUEZON_ADDRESS, R2_TEST, TEMP_MEDIA, _jpeg_bytes, _lawn_centre, _photo_with_gps, designer_setup


class GenerateLayoutsViewTests(APITestCase):
    """AI Garden Designer: hybrid Gemini + smart layout engine. Customers always get 3 designs."""

    setUp = designer_setup   # helpers.py: shared with the site and layout tests

    def _ai_design(self, plants):
        from apps.library.garden_ai import GardenDesignSchema, PlantArrangement
        response = MagicMock()
        response.parsed = GardenDesignSchema(
            design_name='Lush / Organic', reasoning='Layered tropical planting.', total_cost=0,
            plants=[PlantArrangement(plant_id=p, gx=gx, gz=gz, rotation=0.0) for p, gx, gz in plants],
            plant_breakdown=[],
        )
        return response

    def _assert_three_valid_designs(self, data, budget=80000):
        from dataclasses import replace
        from apps.library import layout_engine as E
        from apps.library.models import InventoryItem, PricingSettings
        from apps.library.pricing import installed_price, plant_budget_from_all_in
        self.assertEqual([d['design_name'] for d in data['designs']], list(E.STYLES))
        ps = PricingSettings.current()
        items = {str(i.id): i for i in InventoryItem.objects.filter(category='plant')}
        specs = [replace(s, price=installed_price(ps, items[s.id])) for s in E.specs_from_inventory(items.values())]
        plant_budget = plant_budget_from_all_in(budget, 120, ps)
        site = E.Site(10, 12, E.zone_cells([z['zone'] for z in data.get('detected_zones', [])]))
        for d in data['designs']:
            plants = [p for p in d['plants'] if not p.get('is_existing')]
            self.assertTrue(plants, d['design_name'])
            plan = E.GardenPlan.from_dict(d['garden_plan'])
            # A 10 × 12 m yard is a lawn garden: grass over the yard, the plants in their own mulched beds
            self.assertEqual(plan.layout, E.LAWN_GARDEN, d['design_name'])
            self.assertGreater(d['garden_plan']['lawn_area'], 60, d['design_name'])
            self.assertEqual(E.check(plants, specs, site, plant_budget, plan), [], d['design_name'])
            self.assertEqual(d['plant_cost'], sum(r['subtotal'] for r in d['plant_breakdown']))
            # The all-in estimate stays within the customer's budget
            self.assertLessEqual(d['cost_breakdown']['total'], budget + 2, d['design_name'])
            self.assertEqual(d['cost_breakdown']['total'], sum(l['amount'] for l in d['cost_breakdown']['lines']))

    # ── validation & access ──────────────────────────────────────────────────
    def test_generate_layouts_without_auth(self):
        self.client.credentials()
        response = self.client.post(self.url, self.valid, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_invalid_input(self):
        for bad in ({'lot_width': 10, 'lot_length': 10}, {'budget': -100, 'lot_width': 10, 'lot_length': 10},
                    {'budget': 'hundred', 'lot_width': 10, 'lot_length': 10}, {'budget': 5000, 'lot_length': 10},
                    {'budget': 5000, 'lot_width': -10, 'lot_length': 10}, {'budget': 5000, 'lot_width': 'ten', 'lot_length': 10},
                    {**self.valid, 'keep_clear_zones': 'not json'}):
            self.assertEqual(self.client.post(self.url, bad, format='json').status_code, 400, bad)

    # ── availability: the feature never depends on Gemini ───────────────────
    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_no_api_key_still_returns_three_smart_layouts(self):
        r = self.client.post(self.url, self.valid, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['ai_status'], 'disabled')
        self.assertTrue(all(d['source'] == 'engine' for d in r.data['designs']))
        self._assert_three_valid_designs(r.data)

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'test_api_key'})
    @patch('google.genai.Client')
    def test_hybrid_ai_design_is_checked_and_repaired(self, mock_client_class):
        mock_client = MagicMock()
        mock_client_class.return_value = mock_client
        # Two oaks in the same cell, a palm over stock, an invented id
        mock_client.models.generate_content.return_value = self._ai_design(
            [('1', 5, 5), ('1', 5, 5), ('3', 2, 2), ('3', 10, 2), ('3', 15, 2), ('999', 8, 8)])
        r = self.client.post(self.url, self.valid, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['ai_status'], 'ok')
        self.assertEqual(mock_client.models.generate_content.call_count, 1)  # one Gemini call, not three
        sources = {d['design_name']: d['source'] for d in r.data['designs']}
        self.assertEqual(sources, {'Symmetrical': 'engine', 'Minimalist': 'engine', 'Lush / Organic': 'ai'})
        lush = r.data['designs'][2]
        self.assertTrue(lush['adjustments'])  # the customer is told what was fixed
        self._assert_three_valid_designs(r.data)

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'test_api_key'})
    @patch('google.genai.Client')
    def test_gemini_failure_falls_back_and_pauses_gemini(self, mock_client_class):
        mock_client = MagicMock()
        mock_client_class.return_value = mock_client
        mock_client.models.generate_content.side_effect = Exception(
            '429 RESOURCE_EXHAUSTED quotaId GenerateRequestsPerDayPerProjectPerModel-FreeTier')
        r = self.client.post(self.url, self.valid, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['ai_status'], 'quota')
        self.assertIn("today's limit", r.data['notice'])
        self._assert_three_valid_designs(r.data)
        # Next request: Gemini isn't even tried until the quota resets
        calls = mock_client.models.generate_content.call_count
        r2 = self.client.post(self.url, {**self.valid, 'seed': 7}, format='json')
        self.assertEqual(r2.data['ai_status'], 'quota')
        self.assertEqual(mock_client.models.generate_content.call_count, calls)

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'test_api_key', 'AI_MODE': 'engine_only'})
    @patch('google.genai.Client')
    def test_engine_only_mode_never_calls_gemini(self, mock_client_class):
        r = self.client.post(self.url, self.valid, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['ai_status'], 'disabled')
        mock_client_class.assert_not_called()

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'test_api_key'})
    @patch('google.genai.Client')
    def test_example_yard_uses_the_engine_only(self, mock_client_class):
        # "Try an example yard": three engine designs, no Gemini call, so the customer's daily AI designs stay unused
        r = self.client.post(self.url, {**self.valid, 'example': '1'}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['ai_status'], 'disabled')
        self.assertEqual(len(r.data['designs']), 3)
        self.assertTrue(all(d['source'] == 'engine' for d in r.data['designs']))
        mock_client_class.assert_not_called()

    # ── quotas ───────────────────────────────────────────────────────────────
    @patch.dict(os.environ, {'GEMINI_API_KEY': 'test_api_key'})
    @patch('google.genai.Client')
    def test_daily_ai_quota_then_smart_layouts_and_cache_is_free(self, mock_client_class):
        from apps.library.garden_ai import AILayoutThrottle
        mock_client = MagicMock()
        mock_client_class.return_value = mock_client
        mock_client.models.generate_content.return_value = self._ai_design([('1', 5, 5), ('2', 10, 10)])
        with patch.object(AILayoutThrottle, 'get_rate', return_value='1/day'):
            AILayoutThrottle.rate, AILayoutThrottle.num_requests = None, None
            self.assertEqual(self.client.post(self.url, self.valid, format='json').data['ai_status'], 'ok')
            # Same request again: served from cache, no Gemini call, no quota used
            again = self.client.post(self.url, self.valid, format='json')
            self.assertEqual(again.status_code, 200)
            self.assertEqual(mock_client.models.generate_content.call_count, 1)
            # A different request: the customer's AI quota is used → smart layouts, not an error
            other = self.client.post(self.url, {**self.valid, 'seed': 3}, format='json')
            self.assertEqual(other.status_code, 200)
            self.assertEqual(other.data['ai_status'], 'user_quota')
            self.assertTrue(all(d['source'] == 'engine' for d in other.data['designs']))
            # Staff are exempt
            staff = User.objects.create_user(username='office', password='pw', is_staff=True)
            self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(staff).access_token}')
            self.assertEqual(self.client.post(self.url, {**self.valid, 'seed': 4}, format='json').data['ai_status'], 'ok')
        AILayoutThrottle.rate, AILayoutThrottle.num_requests = None, None

    # ── keep-clear zones ─────────────────────────────────────────────────────
    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_customer_zones_are_kept_clear(self):
        from apps.library import layout_engine as E
        zones = ['foreground_center', 'midground_left']
        r = self.client.post(self.url, {**self.valid, 'keep_clear_zones': zones}, format='json')
        self.assertEqual(r.data['zone_scan'], 'customer')
        cells = E.zone_cells(zones)
        for d in r.data['designs']:
            for p in d['plants']:
                if not p.get('is_existing'):
                    self.assertNotIn((int(p['x'] / 0.5), int(p['z'] / 0.6)), cells)

    def test_zone_orientation_front_is_near_the_viewer(self):
        from apps.library import layout_engine as E
        from apps.library.utils import resolve_coordinates
        # z grows towards the viewer in the 3D/AR view, so "foreground" must be the high-z rows
        self.assertGreater(resolve_coordinates('foreground_center', 10, 10)['z'],
                           resolve_coordinates('background_perimeter', 10, 10)['z'])
        self.assertEqual(E.ZONES['background_perimeter']['gz'], (0, 4))

    @patch('apps.library.garden_ai.scan_image_zones')
    @patch.dict(os.environ, {'GEMINI_API_KEY': 'test_api_key'})
    def test_scan_zones_reports_failure_instead_of_hiding_it(self, mock_scan):
        url = '/api/scan-zones/'
        photo = SimpleUploadedFile('yard.jpg', _jpeg_bytes(), content_type='image/jpeg')   # a real photo: non-photos are refused before Gemini
        mock_scan.return_value = ([{'zone': 'foreground_left', 'label': 'path', 'blocks_planting': True,
                                    'is_existing': True}], None)
        r = self.client.post(url, {'image': photo}, format='multipart')
        self.assertEqual(r.data, {'status': 'ok', 'zones': mock_scan.return_value[0]})
        mock_scan.return_value = ([], 'unavailable')
        photo.seek(0)
        r = self.client.post(url, {'image': photo}, format='multipart')
        self.assertEqual(r.data['status'], 'failed')  # the UI asks the customer to mark zones

    # ── the engine's guarantees, on random gardens ───────────────────────────
    def test_engine_rules_hold_on_random_gardens(self):
        import random
        from apps.library import layout_engine as E
        rng = random.Random(42)
        # Growing needs that clash: Fern (high water) vs Rose (low water), Bamboo (aggressive roots),
        # Rose is a low sun-lover next to tall canopy — the engine must keep the companion gaps too
        base = [('1', 'Oak', 1000, 4.0, 'full_sun', 'moderate', False),
                ('2', 'Fern', 500, 1.0, 'full_shade', 'high', False),
                ('3', 'Bamboo', 800, 5.0, 'full_sun', 'moderate', True),
                ('4', 'Rose', 200, 0.5, 'full_sun', 'low', False)]
        for case in range(60):
            specs = [E.PlantSpec(i, n, p, rng.randint(1, 30), h, E.spacing_for(h), sun, water, inv)
                     for i, n, p, h, sun, water, inv in base]
            site = E.Site(rng.uniform(3, 25), rng.uniform(3, 25),
                          E.zone_cells(rng.sample(list(E.ZONES), rng.randint(0, 3))))
            budget = rng.choice([800, 3000, 9000, 30000])
            # Garden features on some cases: a seat or two and a rock group
            seat = E.PlantSpec('s', 'Bench', 300, rng.randint(0, 3), 0.8, E.SEAT_PAD, kind='seat')
            rock = E.PlantSpec('r', 'Rock', 150, rng.randint(0, 9), 0.6, 0.8, kind='rock')
            features = [(seat, rng.randint(1, 2)), (rock, rng.randint(1, 6))] if case % 2 else []
            every = specs + [f for f, _ in features]
            for style in E.STYLES:
                d = E.generate(style, specs, site, budget, seed=case, features=features)
                plan = E.GardenPlan.from_dict(d['garden_plan'])
                self.assertEqual(plan, E.garden_plan(style, site, specs, case))
                self.assertEqual(E.check(d['plants'], every, site, budget, plan), [], (case, style))
            messy = [{'plant_id': rng.choice(['1', '2', '3', '4', '999', 's']), 'x': rng.uniform(-2, 27),
                      'z': rng.uniform(-2, 27), 'rotation': 0} for _ in range(rng.randint(0, 40))]
            fixed, _ = E.repair(messy, specs, site, budget, seed=case, features=features)
            plan = E.garden_plan('Lush / Organic', site, specs, case)
            self.assertEqual(E.check(fixed, every, site, budget, plan), [], (case, 'repair'))

    # ── open lawn: beds around the edges, a usable lawn in the middle ─────────
    def test_designs_keep_an_open_lawn(self):
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('palm', 'Palm', 2500, 60, 3.0, E.spacing_for(7.0), mature=7.0),
                 E.PlantSpec('croton', 'Croton', 300, 200, 0.8, E.spacing_for(1.5), mature=1.5),
                 E.PlantSpec('lantana', 'Lantana', 150, 400, 0.3, E.spacing_for(0.5), 'full_sun', 'low', mature=0.5)]
        site = E.Site(10, 12)
        for style in E.STYLES:
            d = E.generate(style, specs, site, 400000, seed=1)   # far more budget than the beds can take
            plan = E.GardenPlan.from_dict(d['garden_plan'])
            by = {s.id: s for s in specs}
            # Nothing on the lawn, and a real lawn: at least 4 m across at its middle
            self.assertFalse([p for p in d['plants'] if plan.depth_inside(p['x'], p['z']) > 0], style)
            self.assertGreaterEqual(plan.depth_inside(*_lawn_centre(plan)), 2.0, style)
            # Tall plants only in the back half; the palm fits the back bed
            tall = [p for p in d['plants'] if by[p['plant_id']].layer == 'tall']
            self.assertTrue(tall, style)
            self.assertTrue(all(p['z'] <= site.length / 2 for p in tall), style)
            if style != 'Minimalist':
                self.assertIn('lawn', d['budget_note'], style)   # says why the budget isn't all used
        # The house can reach the lawn through the front border
        sym = E.garden_plan('Symmetrical', site, specs)
        self.assertGreater(sym.front, 0)
        self.assertGreater(sym.depth_inside(5, 11.9), 0)        # the entry, at the front edge
        # A small courtyard is planted freely; a narrow side yard keeps a 2 m strip open
        self.assertIsNone(E.garden_plan('Symmetrical', E.Site(3, 3), specs).lawn)
        narrow = E.garden_plan('Lush / Organic', E.Site(3, 15), specs)
        self.assertAlmostEqual(3 - 2 * narrow.side, E.MIN_OPEN, places=3)

    # ── the yard's conditions: sun, care level, lawn ──────────────────────────
    def test_shade_yard_and_low_maintenance_choose_suitable_plants(self):
        from apps.library.models import InventoryItem
        InventoryItem.objects.filter(id=2).update(sunlight='full_shade', water_need='moderate')   # Fern
        InventoryItem.objects.filter(id=4).update(sunlight='full_sun', water_need='high')        # Rose
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [], 'sun': 'shade'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            used = {p['plant_id'] for p in d['plants'] if not p.get('is_existing')}
            self.assertNotIn('4', used, d['design_name'])                 # a full-sun rose in a shady yard
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': [], 'maintenance': 'low'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            used = {p['plant_id'] for p in d['plants'] if not p.get('is_existing')}
            self.assertNotIn('4', used, d['design_name'])                 # thirsty: not for a low-care garden
        # The customer's own picks are kept, with a heads-up
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': ['2', '4'], 'sun': 'shade'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        d = r.data['designs'][0]
        self.assertIn('Rose needs full sun', ' '.join(d['adjustments']))
        self.assertIn('4', {p['plant_id'] for p in d['plants']})
        self.assertEqual(self.client.post(self.url, {**self.valid, 'sun': 'dark'}, format='json').status_code, 400)

    def test_sun_wins_over_upkeep_when_both_cannot_be_met(self):
        from apps.library import layout_engine as E
        from apps.library.garden_ai import suit_conditions
        sunny = E.PlantSpec('1', 'Croton', 300, 9, 0.8, 0.6, 'full_sun', 'low')
        thirsty_shade = E.PlantSpec('2', 'Peace Lily', 250, 9, 0.6, 0.45, 'full_shade', 'high')
        # Shade + low upkeep: no plant meets both. Keep the shade plant (the light is what kills), say why
        specs, notes = suit_conditions([sunny, thirsty_shade], 'shade', 'low', chosen=False)
        self.assertEqual([s.id for s in specs], ['2'])
        self.assertIn('a little more care', notes[0])
        # No plant suits the light at all: the wider catalogue, with a note
        specs, notes = suit_conditions([sunny], 'shade', 'medium', chosen=False)
        self.assertEqual([s.id for s in specs], ['1'])
        self.assertIn('that much shade', notes[0])

    def test_low_maintenance_plants_the_beds_sparingly(self):
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('croton', 'Croton', 300, 400, 0.8, E.spacing_for(0.8)),
                 E.PlantSpec('lantana', 'Lantana', 150, 400, 0.3, E.spacing_for(0.3))]
        site = E.Site(10, 12)
        for style in E.STYLES:
            plan = E.garden_plan(style, site, specs)
            cap = E.low_care_cap(site, plan)
            full = E.generate(style, specs, site, 400000, seed=1)
            easy = E.generate(style, specs, site, 400000, seed=1, max_plants=cap)
            self.assertLessEqual(len(easy['plants']), cap, style)
            if style == 'Minimalist' and len(full['plants']) <= cap:   # already sparser than the cap: unchanged
                self.assertEqual(easy['plants'], full['plants'])
                continue
            self.assertLess(len(easy['plants']), len(full['plants']), style)
            self.assertIn('low-maintenance', easy['budget_note'], style)

    def test_lawn_is_priced_as_turf_and_beds_as_soil_and_mulch(self):
        from apps.library.models import PricingSettings
        from apps.library.pricing import fixed_costs, project_estimate
        ps = PricingSettings.current()
        # No lawn: unchanged (site prep + soil & mulch on the whole area)
        self.assertEqual(fixed_costs(ps, 100), (ps.site_prep_per_sqm + ps.materials_per_sqm) * 100 + ps.mobilization_fee)
        est = project_estimate({}, {}, 100, ps, lawn_sqm=40)
        by = {l['key']: l for l in est['lines']}
        self.assertEqual(by['materials']['amount'], int(ps.materials_per_sqm * 60))     # the beds only
        self.assertEqual(by['turf']['amount'], int(ps.turf_per_sqm * 40))
        self.assertEqual(by['site_prep']['amount'], int(ps.site_prep_per_sqm * 100))
        # Keeping the existing grass: no turf, and the lawn isn't dug up
        keep = {l['key']: l for l in project_estimate({}, {}, 100, ps, lawn_sqm=40, new_lawn=False)['lines']}
        self.assertNotIn('turf', keep)
        self.assertEqual(keep['site_prep']['amount'], int(ps.site_prep_per_sqm * 60))
        # Through the API: every design has a turf line for its own lawn, and stays within budget
        r = self.client.post(self.url, self.valid, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            turf = next(l for l in d['cost_breakdown']['lines'] if l['key'] == 'turf')
            self.assertAlmostEqual(turf['amount'], float(ps.turf_per_sqm) * d['garden_plan']['lawn_area'], delta=1)
        kept = self.client.post(self.url, {**self.valid, 'lawn': 'keep'}, format='json').data
        for d in kept['designs']:
            self.assertNotIn('turf', [l['key'] for l in d['cost_breakdown']['lines']])
            self.assertLessEqual(d['cost_breakdown']['total'], 80000 + 2)

    def test_repair_moves_ai_plants_off_the_lawn(self):
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('palm', 'Palm', 500, 20, 5.0, E.spacing_for(5.0)),
                 E.PlantSpec('fern', 'Fern', 100, 50, 1.0, E.spacing_for(1.0))]
        site = E.Site(10, 12)
        plan = E.garden_plan('Lush / Organic', site, specs)
        cx, cz = _lawn_centre(plan)
        ai = [{'plant_id': 'fern', 'x': cx, 'z': cz, 'rotation': 0},          # mid-lawn
              {'plant_id': 'palm', 'x': 5, 'z': 11, 'rotation': 0}]           # tall plant at the front
        fixed, notes = E.repair(ai, specs, site, 600)
        self.assertEqual(len(fixed), 2)                                         # moved, not dropped
        self.assertEqual(E.check(fixed, specs, site, 600, plan), [])
        self.assertIn('Moved 2 plants into the beds', ' '.join(notes))

    # ── botanical compatibility ──────────────────────────────────────────────
    def test_companion_gap_rules(self):
        from apps.library import layout_engine as E
        spec = lambda h, sun='full_sun', water='moderate', inv=False: E.PlantSpec('x', 'x', 1, 1, h, 1.0, sun, water, inv)
        self.assertEqual(E.companion_gap(spec(1), spec(1)), 0)
        self.assertEqual(E.companion_gap(spec(1, water='low'), spec(1, water='high')), E.HYDROZONE_GAP)
        self.assertEqual(E.companion_gap(spec(1, water='low'), spec(1, water='moderate')), 0)
        self.assertEqual(E.companion_gap(spec(5, inv=True), spec(1)), E.ROOT_BARRIER_GAP)
        self.assertEqual(E.companion_gap(spec(5, inv=True), spec(5, inv=True)), 0)
        self.assertEqual(E.companion_gap(spec(4), spec(0.4)), E.CANOPY_GAP)
        self.assertEqual(E.companion_gap(spec(4), spec(0.4, sun='full_shade')), 0)  # shade plants belong there
        self.assertEqual(E.min_distance(spec(1, water='low'), spec(1, water='high')), 1.0 + E.HYDROZONE_GAP)

    # ── the customer's plant choice is binding ───────────────────────────────
    @patch.dict(os.environ, {'GEMINI_API_KEY': 'test_api_key'})
    @patch('google.genai.Client')
    def test_designs_use_only_the_chosen_plants(self, mock_client_class):
        mock_client = MagicMock()
        mock_client_class.return_value = mock_client
        # The AI slips in a palm (3) and a rose (4) the customer didn't choose
        mock_client.models.generate_content.return_value = self._ai_design(
            [('1', 3, 3), ('2', 10, 10), ('3', 15, 3), ('4', 8, 17)])
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': ['1', '2']}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['ai_status'], 'ok')
        prompt = mock_client.models.generate_content.call_args.kwargs['contents']
        self.assertIn("ID '1'", prompt)
        self.assertNotIn("ID '3'", prompt)   # the AI is only shown the chosen plants
        for d in r.data['designs']:
            used = {p['plant_id'] for p in d['plants'] if not p.get('is_existing')}
            self.assertTrue(used, d['design_name'])
            self.assertLessEqual(used, {'1', '2'}, d['design_name'])

    def test_no_choice_means_the_whole_catalog(self):
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': []}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        used = {p['plant_id'] for d in r.data['designs'] for p in d['plants'] if not p.get('is_existing')}
        self.assertGreater(len(used), 2)

    def test_chosen_plants_that_are_sold_out(self):
        from apps.library.models import InventoryItem
        InventoryItem.objects.filter(id=2).update(stock_quantity=0)
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': ['1', '2']}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            self.assertIn('Left out Fern: not available right now', ' '.join(d['adjustments']), d['design_name'])
            self.assertLessEqual({p['plant_id'] for p in d['plants'] if not p.get('is_existing')}, {'1'})
        InventoryItem.objects.filter(id=1).update(stock_quantity=0)
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': ['1', '2'], 'seed': 2}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('None of the plants you chose are available', r.data['error'])

    # ── garden features (seating, accent rocks) ───────────────────────────────
    def _features_setup(self):
        from apps.library.models import InventoryItem
        InventoryItem.objects.create(id=50, name='Outdoor bench', category='furniture', unit_price=3000,
                                     stock_quantity=4, real_world_size=0.8, model_file='outdoor_bench.glb')
        InventoryItem.objects.create(id=51, name='Volcanic rock', category='hardscape', unit_price=500,
                                     stock_quantity=20, real_world_size=0.6, model_file='volcanic_rock.glb')

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_features_are_placed_priced_and_keep_a_walkway(self):
        from dataclasses import replace
        from apps.library import layout_engine as E
        from apps.library.models import InventoryItem, PricingSettings
        from apps.library.pricing import installed_price, plant_budget_from_all_in
        self._features_setup()
        r = self.client.post(self.url, {**self.valid, 'features': [{'id': 50, 'quantity': 2}, {'id': 51, 'quantity': 3}]},
                             format='json')
        self.assertEqual(r.status_code, 200, r.data)
        ps = PricingSettings.current()
        items = list(InventoryItem.objects.filter(category='plant'))
        feats = list(InventoryItem.objects.filter(id__in=[50, 51]))
        specs = [replace(s, price=installed_price(ps, i)) for s, i in zip(E.specs_from_inventory(items), items)]
        specs += [replace(s, price=installed_price(ps, i)) for s, i in zip(E.feature_specs_from_inventory(feats), feats)]
        site = E.Site(10, 12)
        for d in r.data['designs']:
            plants = [p for p in d['plants'] if not p.get('is_existing')]
            ids = [p['plant_id'] for p in plants]
            self.assertEqual((ids.count('50'), ids.count('51')), (2, 3), d['design_name'])
            self.assertEqual(E.check(plants, specs, site, plant_budget_from_all_in(80000, 120, ps)), [], d['design_name'])
            rows = {row['plant_id']: row for row in d['plant_breakdown']}
            self.assertEqual(rows['50']['quantity'], 2)
            self.assertEqual(rows['50']['category'], 'furniture')
            order = [row['category'] for row in d['plant_breakdown']]
            self.assertEqual(order, sorted(order, key=['plant', 'hardscape', 'furniture'].index))
            self.assertEqual(rows['51']['subtotal'], 1500)
            self.assertLessEqual(d['cost_breakdown']['total'], 80000 + 2)

    def test_feature_requests_are_validated(self):
        self._features_setup()
        for features, msg in [([{'id': 50, 'quantity': 3}], 'at most 2 seats'),
                              ([{'id': 1, 'quantity': 1}], 'no longer available'),   # a plant isn't a feature
                              ([{'id': 51, 'quantity': 11}], 'choose at most 10 boulders'),    # 10 × 12 m: 120 m² → 10
                              ([{'id': 51, 'quantity': 301}], 'between 1 and 300'),
                              ([{'quantity': 1}], 'numeric id')]:
            r = self.client.post(self.url, {**self.valid, 'features': features}, format='json')
            self.assertEqual(r.status_code, 400, features)
            self.assertIn(msg, r.data['error'])

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_small_garden_stones_come_by_the_dozen_in_clusters_and_cost_less_to_place(self):
        from apps.library.models import InventoryItem, PricingSettings
        from apps.library.pricing import installed_price, labour_rate, layer_of
        stone = InventoryItem.objects.create(id=52, name='River stones (small)', category='hardscape', unit_price=40,
                                             stock_quantity=200, real_world_size=0.22, model_file='blueish_river_rock.glb')
        boulder = InventoryItem.objects.create(id=53, name='River rock', category='hardscape', unit_price=500,
                                               stock_quantity=20, real_world_size=0.6, model_file='blueish_river_rock.glb')
        ps = PricingSettings.current()
        self.assertEqual((layer_of(stone), layer_of(boulder)), ('stone', 'other'))
        self.assertEqual(labour_rate(ps, 'stone'), ps.install_other / 5)          # a fifth of setting a boulder
        self.assertEqual(installed_price(ps, stone), int(40 + ps.install_other / 5))
        r = self.client.post(self.url, {**self.valid, 'budget': 150000, 'features': [{'id': 52, 'quantity': 24}]}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            stones = [p for p in d['plants'] if p['plant_id'] == '52']
            self.assertEqual(len(stones), 24, d['design_name'])
            # in clusters (about seven each), not one long scatter: every stone has a neighbour within 1 m
            for p in stones:
                near = min(((p['x'] - q['x']) ** 2 + (p['z'] - q['z']) ** 2) ** 0.5 for q in stones if q is not p)
                self.assertLess(near, 1.0, (d['design_name'], p))

    def test_every_pick_amount_and_feature_is_in_every_style(self):
        """The customer's brief comes first in all three styles (2026-11-12: 3 bamboo came out as 2 / 1 / 0, a
        picked palm vanished without a word, and the stones went missing)."""
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('bamboo', 'Bamboo', 650, 50, 5.0, E.spacing_for(8.0, 150), mature=8.0, is_invasive=True),
                 E.PlantSpec('palm', 'Christmas Palm', 850, 7, 4.0, E.spacing_for(6.5, 250), mature=6.5),
                 E.PlantSpec('croton', 'Croton', 100, 95, 1.0, E.spacing_for(1.8), mature=1.8),
                 E.PlantSpec('strelitzia', 'Strelitzia', 400, 34, 1.2, E.spacing_for(1.5), mature=1.5),
                 E.PlantSpec('geranium', 'Geranium', 85, 64, 0.4, E.spacing_for(0.5), mature=0.5)]
        bench = E.PlantSpec('bench', 'Bamboo bench', 3500, 5, 0.8, E.SEAT_PAD, kind='seat')
        stones = E.PlantSpec('stones', 'River stones (small)', 40, 400, 0.22, 0.32, kind='rock')
        site = E.Site(10, 12)
        for style in E.STYLES:
            d = E.generate(style, specs, site, 40000, [s.id for s in specs], 7, [(bench, 1), (stones, 12)],
                           quantities={'bamboo': 3})
            ids = [p['plant_id'] for p in d['plants']]
            self.assertEqual(ids.count('bamboo'), 3, style)                          # the amount, exactly
            self.assertEqual((ids.count('bench'), ids.count('stones')), (1, 12), style)   # their features
            for s in specs:
                self.assertIn(s.id, ids, f'{style}: {s.name} missing, notes {d["feature_notes"]}')
            plan = E.GardenPlan.from_dict(d['garden_plan'])
            self.assertEqual(E.check(d['plants'], specs + [bench, stones], site, 40000, plan), [], style)
            # the bamboo is a row along the back fence (a screen), not three trees dotted about
            zs = {p['z'] for p in d['plants'] if p['plant_id'] == 'bamboo'}
            self.assertEqual(len(zs), 1, style)

    def test_plant_amounts_are_met_or_explained(self):
        from apps.library import layout_engine as E
        from apps.library.models import InventoryItem
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': ['1', '2', '4'],
                                        'plant_qty': [{'id': 4, 'quantity': 12}, {'id': 1, 'quantity': 9}]}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        specs = {s.id: s for s in E.specs_from_inventory(InventoryItem.objects.all())}
        site = E.Site(10, 12)
        for d in r.data['designs']:
            ids = [p['plant_id'] for p in d['plants'] if not p.get('is_existing')]
            self.assertEqual(d['source'], 'engine', d['design_name'])                 # amounts: never the AI's guess
            self.assertEqual(ids.count('4'), 12, d['design_name'])                   # roses: exactly as asked
            oaks = ids.count('1')
            self.assertLessEqual(oaks, 9, d['design_name'])                          # never more than asked
            if oaks < 9:                                                             # fewer: said why
                self.assertTrue(any(f'Fitted {oaks} of your 9 Oak Tree' in n for n in d['adjustments']), d['adjustments'])
            self.assertEqual(E.check(d['plants'], list(specs.values()), site, 10 ** 9), [], d['design_name'])

    def test_plant_amounts_are_validated(self):
        for qty, msg in [([{'id': 3, 'quantity': 2}], 'only for plants you picked'),
                         ([{'id': 1, 'quantity': 0}], 'between 1 and 300'),
                         ([{'id': 1}], 'numeric id and quantity')]:
            r = self.client.post(self.url, {**self.valid, 'plant_qty': qty}, format='json')
            self.assertEqual(r.status_code, 400, qty)
            self.assertIn(msg, r.data['error'])

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_rock_limits_follow_the_yard_size(self):
        from apps.library.garden_ai import rock_limits
        self.assertEqual(rock_limits(20), (3, 24))          # a small front yard: the floors
        self.assertEqual(rock_limits(120), (10, 120))
        self.assertEqual(rock_limits(2500), (30, 300))      # a big lot: the ceilings
        self._features_setup()
        InventoryItem = __import__('apps.library.models', fromlist=['InventoryItem']).InventoryItem
        InventoryItem.objects.filter(id=51).update(stock_quantity=40)
        big = {**self.valid, 'lot_width': 20, 'lot_length': 15, 'budget': 400000}   # 300 m² → 25 boulders
        r = self.client.post(self.url, {**big, 'features': [{'id': 51, 'quantity': 15}]}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            placed = sum(p['plant_id'] == '51' for p in d['plants'])
            notes = ' '.join(d['adjustments'])
            self.assertTrue(placed == 15 or 'Left out' in notes, (d['design_name'], placed, notes))
            self.assertGreater(placed, 9, d['design_name'])   # more than the old fixed limit of 9
        r = self.client.post(self.url, {**self.valid, 'features': [{'id': 51, 'quantity': 15}]}, format='json')
        self.assertEqual(r.status_code, 400)                  # the same 15 in a 120 m² yard is too many

    def test_no_groundcover_in_designs_even_when_stocked_or_picked(self):
        """Every design is a lawn garden (2026-12-01): grass round the plants' mulched beds, never a groundcover carpet
        (a groundcover the customer picks is left out quietly: it isn't a plant to place)."""
        from apps.library.models import InventoryItem
        InventoryItem.objects.create(id=60, name='Mani-mani', category='plant', is_groundcover=True, unit_price=180,
                                     stock_quantity=300, real_world_size=0.15, sunlight='full_sun')
        InventoryItem.objects.create(id=61, name='Asiatic jasmine', category='plant', is_groundcover=True, unit_price=240,
                                     stock_quantity=300, real_world_size=0.15, sunlight='full_shade')
        for picks in ([], ['2', '61']):
            r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': picks, 'budget': 150000}, format='json')
            self.assertEqual(r.status_code, 200, r.data)
            for d in r.data['designs']:
                self.assertFalse({p['plant_id'] for p in d['plants']} & {'60', '61'}, d['design_name'])
                self.assertEqual(d.get('groundcover') or [], [], d['design_name'])
                self.assertFalse(any(l.get('groundcover') for l in d['plant_breakdown']), d['design_name'])
                self.assertFalse(any(n.startswith('Groundcover') or 'not available' in n for n in d['adjustments']),
                                 d['adjustments'])
                self.assertEqual(d['garden_plan']['layout'], 'lawn_garden', d['design_name'])

    def test_planting_follows_designer_rules(self):
        """Focal specimen, a repeated palette in drifts round the lawn, low plants on the lawn edge, matching edging."""
        import math
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('palm', 'Palm', 2500, 20, 3.0, E.spacing_for(7.0), mature=7.0),
                 E.PlantSpec('plumeria', 'Plumeria', 900, 20, 2.0, E.spacing_for(4.0), mature=4.0),
                 E.PlantSpec('croton', 'Croton', 300, 200, 0.8, E.spacing_for(1.5), mature=1.5),
                 E.PlantSpec('heliconia', 'Heliconia', 350, 200, 1.0, E.spacing_for(1.8), mature=1.8),
                 E.PlantSpec('lily', 'Peace lily', 250, 300, 0.4, E.spacing_for(0.6), mature=0.6),
                 E.PlantSpec('geranium', 'Geranium', 120, 400, 0.3, E.spacing_for(0.5), mature=0.5)]
        by = {s.id: s for s in specs}
        site = E.Site(10, 12)
        d = E.generate('Lush / Organic', specs, site, 120000, seed=2)
        plan = E.GardenPlan.from_dict(d['garden_plan'])
        self.assertEqual(E.check(d['plants'], specs, site, 120000), [])
        # The focal specimen: the dearest tall plant, in the back bed near the lawn's centre line
        palms = [p for p in d['plants'] if p['plant_id'] == 'palm']
        self.assertTrue(any(abs(p['x'] - plan.lawn[1]) < 2.5 and p['z'] < plan.back + 0.5 for p in palms), palms)
        # Low plants frame the lawn: many within a metre of its edge
        lows = [p for p in d['plants'] if by[p['plant_id']].layer == 'low']
        edge = [p for p in lows if -1.0 <= plan.depth_inside(p['x'], p['z']) < 0]
        self.assertGreaterEqual(len(edge), 8, len(edge))
        # Repetition: some mid or low plant appears in groups on opposite sides of the lawn
        sides = {}
        for p in d['plants']:
            if by[p['plant_id']].layer in ('mid', 'low'):
                sides.setdefault(p['plant_id'], set()).add(p['x'] < plan.lawn[1])
        self.assertTrue(any(len(v) == 2 for v in sides.values()), sides)
        # Symmetrical: the low border's plant repeats as edging down both side beds, mirrored
        d = E.generate('Symmetrical', specs, site, 120000, seed=2)
        plan = E.GardenPlan.from_dict(d['garden_plan'])
        x0 = plan.lawn[1]
        edging = [p for p in d['plants'] if by[p['plant_id']].layer == 'low' and abs(p['x'] - x0) < 0.6
                  and plan.back < p['z'] < site.length - plan.front]
        self.assertGreaterEqual(len(edging), 3, edging)
        for p in edging:
            self.assertTrue(any(abs(q['x'] - (10 - p['x'])) < 0.01 and abs(q['z'] - p['z']) < 0.01 and q['plant_id'] == p['plant_id']
                                for q in d['plants']), p)

    def test_features_that_dont_fit_are_reported(self):
        from apps.library import layout_engine as E
        plants = [E.PlantSpec('p', 'Palm', 500, 20, 4.0, E.spacing_for(4.0))]
        seat = E.PlantSpec('s', 'Bench', 300, 5, 0.8, E.SEAT_PAD, kind='seat')
        d = E.generate('Lush / Organic', plants, E.Site(3, 3), 5000, features=[(seat, 2)])
        self.assertEqual(sum(p['plant_id'] == 's' for p in d['plants']), 1)   # a 3 m lot fits one seat
        self.assertIn('Left out 1 garden feature (Bench)', d['feature_notes'][0])

    def test_shade_plants_are_planted_in_shade(self):
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('palm', 'Palm', 500, 20, 4.0, E.spacing_for(4.0)),
                 E.PlantSpec('lily', 'Peace Lily', 250, 40, 0.6, 0.45, 'full_shade', 'high')]
        site = E.Site(10, 12)
        for style in E.STYLES:
            plants = E.generate(style, specs, site, 30000, ['lily'], seed=3)['plants']
            lilies = [p for p in plants if p['plant_id'] == 'lily']
            self.assertTrue(lilies, style)
            # Not in the sunny front border: (nearly) every shade plant sits beside a tall plant
            palms = [p for p in plants if p['plant_id'] == 'palm']
            shaded = [q for q in lilies if any(math.hypot(q['x'] - t['x'], q['z'] - t['z']) <= 3.0 for t in palms)]
            self.assertGreaterEqual(len(shaded), 0.8 * len(lilies), style)

    def test_compatibility_warnings(self):
        from apps.library.compatibility import evaluate_plant_compatibility, format_compatibility_prompt_note
        plants = [{'id': 1, 'name': 'Plumeria', 'water_need': 'low', 'real_world_size': 2.0},
                  {'id': 2, 'name': 'Banana', 'water_need': 'high', 'real_world_size': 3.5},
                  {'id': 3, 'name': 'Bamboo', 'is_invasive': True, 'real_world_size': 5.0},
                  {'id': 4, 'name': 'Geranium', 'water_need': 'low', 'real_world_size': 0.4},
                  {'id': 5, 'name': 'Fern', 'sunlight': 'full_shade', 'real_world_size': 1.0}]
        ids = {w['id'] for w in evaluate_plant_compatibility(plants)}
        self.assertEqual(ids, {'moisture_conflict', 'sunlight_conflict', 'invasive_roots', 'canopy_shading'})
        self.assertEqual(evaluate_plant_compatibility(plants[:1]), [])
        self.assertEqual(evaluate_plant_compatibility([plants[0], plants[3]]), [])  # both low water: fine
        self.assertIn('Banana', format_compatibility_prompt_note(evaluate_plant_compatibility(plants[:2])))

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_conflicting_preferred_plants_still_generate_with_warnings(self):
        from apps.library.models import InventoryItem
        InventoryItem.objects.filter(id=2).update(water_need='high')
        InventoryItem.objects.filter(id=4).update(water_need='low')
        r = self.client.post(self.url, {**self.valid, 'preferred_plant_ids': ['2', '4']}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([w['id'] for w in r.data['compatibility_warnings']], ['moisture_conflict'])
        self._assert_three_valid_designs(r.data)  # check() includes the watering-zone gap

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_budget_too_small_for_the_site_says_what_it_takes(self):
        r = self.client.post(self.url, {**self.valid, 'budget': 20000}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn("doesn't cover the basics", r.data['error'])
        self.assertGreater(r.data['min_budget'], 20000)
        ok = self.client.post(self.url, {**self.valid, 'budget': r.data['min_budget']}, format='json')
        self.assertEqual(ok.status_code, 200)

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_budget_range_gives_three_styles_for_the_same_budget(self):
        # (2026-11-12: was good / better / best across the range — Minimalist at the low end looked like it ignored
        # the budget. Now every style aims at the top of the range and spends it its own way.)
        r = self.client.post(self.url, {**self.valid, 'budget': None, 'budget_min': 60000, 'budget_max': 120000},
                             format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['budget_range'], {'min': 60000, 'max': 120000})
        for d in r.data['designs']:
            self.assertEqual(d['target_budget'], 120000, d['design_name'])
            self.assertLessEqual(d['cost_breakdown']['total'], d['target_budget'] + 2, d['design_name'])

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_range_low_end_is_lifted_to_a_workable_budget(self):
        r = self.client.post(self.url, {**self.valid, 'budget': None, 'budget_min': 1000, 'budget_max': 90000},
                             format='json')
        self.assertEqual(r.status_code, 200, r.data)
        minimalist = next(d for d in r.data['designs'] if d['design_name'] == 'Minimalist')
        self.assertGreater(minimalist['target_budget'], 1000)
        self.assertTrue([p for p in minimalist['plants'] if not p.get('is_existing')])

    @patch.dict(os.environ, {'GEMINI_API_KEY': 'your_gemini_api_key_here'})
    def test_plants_only_mode_has_no_labour_or_site_work(self):
        r = self.client.post(self.url, {**self.valid, 'budget': None, 'budget_min': 5000, 'budget_max': 10000,
                                        'install': False}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(r.data['install'])
        for d in r.data['designs']:
            keys = [l['key'] for l in d['cost_breakdown']['lines']]
            self.assertEqual(keys, ['plants', 'delivery'])
            self.assertLessEqual(d['cost_breakdown']['total'], d['target_budget'])
            self.assertEqual(d['cost_breakdown']['low'], d['cost_breakdown']['high'])  # exact catalog prices

    def test_inverted_range_is_rejected(self):
        r = self.client.post(self.url, {**self.valid, 'budget': None, 'budget_min': 90000, 'budget_max': 50000},
                             format='json')
        self.assertEqual(r.status_code, 400)

    def test_budget_suggestion_for_the_yard(self):
        r = self.client.get('/api/pricing/suggest/', {'area_sqm': 120})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['bands'][2]['label'], '₱50K – ₱100K')   # same labels as the Project Hub
        low, high = r.data['suggested']['low'], r.data['suggested']['high']
        self.assertLess(low, high)
        self.assertGreaterEqual(low, 15000)                               # never below the minimum project
        small = self.client.get('/api/pricing/suggest/', {'area_sqm': 120, 'mode': 'plants'}).data
        self.assertLess(small['suggested']['high'], high)                 # plants only costs less
        self.assertEqual(self.client.get('/api/pricing/suggest/', {'area_sqm': 'x'}).status_code, 400)

    def test_engine_explains_unused_budget(self):
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('1', 'Oak', 1000, 2, 4.0, E.spacing_for(4.0))]
        d = E.generate('Minimalist', specs, E.Site(8, 8), 100000)   # room in the back bed for both oaks
        self.assertIn('stock', d['budget_note'].lower())


class CustomerEditReviewTests(APITestCase):
    """AI Designer phase B: designer's notes and "Tidy up" on a design the customer edited in 3D."""

    def _random_case(self, rng, E, case):
        base = [('1', 'Oak', 1000, 4.0, 'full_sun', 'moderate', False),
                ('2', 'Fern', 500, 1.0, 'full_shade', 'high', False),
                ('3', 'Bamboo', 800, 5.0, 'full_sun', 'moderate', True),
                ('4', 'Rose', 200, 0.5, 'full_sun', 'low', False)]
        specs = [E.PlantSpec(i, n, p, rng.randint(5, 30), h, E.spacing_for(h), sun, water, inv)
                 for i, n, p, h, sun, water, inv in base]
        site = E.Site(rng.uniform(4, 20), rng.uniform(4, 20), E.zone_cells(rng.sample(list(E.ZONES), rng.randint(0, 2))))
        seat = E.PlantSpec('s', 'Bench', 300, 2, 0.8, E.SEAT_PAD, kind='seat')
        rock = E.PlantSpec('r', 'Rock', 150, 9, 0.6, 0.8, kind='rock')
        features = [(seat, 1), (rock, 3)] if case % 2 else []
        return specs, site, features, specs + [f for f, _ in features]

    def test_engine_designs_get_no_notes_and_tidy_settles_random_edits(self):
        import random
        from apps.library import layout_engine as E
        rng = random.Random(7)
        for case in range(30):
            specs, site, features, every = self._random_case(rng, E, case)
            for style in E.STYLES:
                d = E.generate(style, specs, site, rng.choice([3000, 9000, 30000]), seed=case, features=features)
                plan = E.GardenPlan.from_dict(d['garden_plan'])
                plants = d['plants']
                # The engine's own design: nothing to say
                self.assertEqual(E.review(plants, every, site, plan), [], (case, style))
                # The customer drags a few things anywhere (seats stay where the engine put them)
                edited = [dict(p) for p in plants]
                movable = [i for i, p in enumerate(edited) if p['plant_id'] != 's']
                for i in rng.sample(movable, min(len(movable), rng.randint(1, 6))):
                    edited[i].update(x=rng.uniform(0.1, site.width - 0.1), z=rng.uniform(0.1, site.length - 0.1))
                dragged = sum(1 for a, b in zip(plants, edited) if (a['x'], a['z']) != (b['x'], b['z']))
                moved, notes = E.tidy(edited, every, site, plan)
                self.assertLessEqual(len(moved), 2 * dragged, (case, style, 'tidy moves only what the edit disturbed'))
                for i, (x, z) in moved.items():
                    self.assertNotEqual(edited[i]['plant_id'], 's', 'seats are never moved')
                    edited[i] = {**edited[i], 'x': x, 'z': z}
                self.assertEqual(len(edited), len(plants), 'tidy never adds or removes')
                if not any('no room' in n for n in notes):
                    self.assertEqual(E.review(edited, every, site, plan), [], (case, style, notes))

    def test_tidy_moves_only_the_plant_dragged_into_a_crowd(self):
        """Browser finding 2026-11-08: one croton dragged among geraniums made tidy move 10 plants."""
        from apps.library import layout_engine as E
        croton = E.PlantSpec('croton', 'Croton', 300, 99, 1.0, E.spacing_for(1.8), mature=1.8)
        geranium = E.PlantSpec('ger', 'Geranium', 80, 99, 0.4, E.spacing_for(0.5), mature=0.5)
        site = E.Site(10, 10)
        plan = E.GardenPlan(lawn=('rect', 2.5, 7.5, 2.5, 7.5))
        border = [{'plant_id': 'ger', 'x': 9.2, 'z': 3.0 + 0.8 * k} for k in range(6)]   # a valid side border
        self.assertEqual(E.review(border, [geranium], site, plan), [])
        edited = border + [{'plant_id': 'croton', 'x': 9.1, 'z': 4.2}]                  # dropped into it
        moved, notes = E.tidy(edited, [croton, geranium], site, plan)
        self.assertEqual(list(moved), [6], notes)
        after = [dict(p) for p in edited]
        after[6].update(x=moved[6][0], z=moved[6][1])
        self.assertEqual(E.review(after, [croton, geranium], site, plan), [])
        same = E.review([{'plant_id': 'ger', 'x': 9.2, 'z': 3.0}, {'plant_id': 'ger', 'x': 9.2, 'z': 3.1}], [geranium], site, plan)
        self.assertTrue(same[0]['message'].startswith('Two Geranium plants are'))

    def test_each_problem_gets_a_plain_note(self):
        from apps.library import layout_engine as E
        palm = E.PlantSpec('palm', 'Christmas Palm', 2500, 9, 4.0, E.spacing_for(6.5), mature=6.5)
        croton = E.PlantSpec('croton', 'Croton', 300, 9, 1.0, E.spacing_for(1.8), mature=1.8)
        bamboo = E.PlantSpec('bamboo', 'Bamboo', 800, 9, 5.0, E.spacing_for(8.0), is_invasive=True, mature=8.0)
        site = E.Site(10, 10, E.zone_cells(['midground_left']))
        plan = E.GardenPlan(lawn=('rect', 3.0, 7.0, 3.0, 7.0))
        kinds = lambda plants: {n['kind'] for n in E.review(plants, [palm, croton, bamboo], site, plan)}  # noqa: E731
        self.assertEqual(kinds([{'plant_id': 'croton', 'x': 5, 'z': 5}]), {'lawn'})
        self.assertIn('forward', kinds([{'plant_id': 'palm', 'x': 1.8, 'z': 9.0}]))
        self.assertEqual(kinds([{'plant_id': 'croton', 'x': 0.1, 'z': 2.0}]), {'edge'})
        self.assertIn('keep_clear', kinds([{'plant_id': 'croton', 'x': 1.5, 'z': 4.0}]))
        notes = E.review([{'plant_id': 'croton', 'x': 9.0, 'z': 1.2}, {'plant_id': 'bamboo', 'x': 9.0, 'z': 2.2}],
                         [croton, bamboo], E.Site(10, 10), plan)
        spacing = [n for n in notes if n['kind'] == 'spacing']
        self.assertEqual(spacing[0]['items'], [0, 1])
        self.assertIn('root barrier', spacing[0]['message'])
        self.assertIn('1 m apart', spacing[0]['message'])

    def test_notes_have_a_short_headline_for_each_plant(self):
        """The plant's details panel shows a few words from that plant's side, then the reason."""
        from apps.library import layout_engine as E
        croton = E.PlantSpec('croton', 'Croton', 300, 9, 1.0, E.spacing_for(1.8), mature=1.8)
        bamboo = E.PlantSpec('bamboo', 'Bamboo', 800, 9, 5.0, E.spacing_for(8.0), is_invasive=True, mature=8.0)
        plan = E.GardenPlan(lawn=('rect', 3.0, 7.0, 3.0, 7.0))
        notes = E.review([{'plant_id': 'croton', 'x': 9.0, 'z': 1.2}, {'plant_id': 'bamboo', 'x': 9.0, 'z': 2.2}],
                         [croton, bamboo], E.Site(10, 10), plan)
        spacing = next(n for n in notes if n['kind'] == 'spacing')
        self.assertTrue(spacing['short'][0].startswith('Too close to the Bamboo: 1 m apart, needs'), spacing['short'])
        self.assertTrue(spacing['short'][1].startswith('Too close to the Croton: 1 m apart, needs'), spacing['short'])
        self.assertIn('root barrier', spacing['advice'])
        self.assertNotIn('apart', spacing['advice'])          # the numbers are in the headline, not repeated
        lawn = E.review([{'plant_id': 'croton', 'x': 5, 'z': 5}], [croton], E.Site(10, 10), plan)
        self.assertEqual(lawn[0]['short'], {0: 'On the open lawn'})
        twins = E.review([{'plant_id': 'croton', 'x': 9, 'z': 1}, {'plant_id': 'croton', 'x': 9, 'z': 1.2}], [croton], E.Site(10, 10), plan)
        self.assertTrue(twins[0]['short'][0].startswith('Too close to another Croton'))

    def test_tidy_one_plant_moves_only_that_plant(self):
        """"Move apart" on one plant: it moves the shortest distance, nothing else does."""
        from apps.library import layout_engine as E
        croton = E.PlantSpec('croton', 'Croton', 300, 99, 1.0, E.spacing_for(1.8), mature=1.8)
        geranium = E.PlantSpec('ger', 'Geranium', 80, 99, 0.4, E.spacing_for(0.5), mature=0.5)
        site = E.Site(10, 10)
        plan = E.GardenPlan(lawn=('rect', 2.5, 7.5, 2.5, 7.5))
        edited = [{'plant_id': 'ger', 'x': 9.2, 'z': 3.0 + 0.8 * k} for k in range(6)] + [{'plant_id': 'croton', 'x': 9.1, 'z': 4.2}]
        specs = [croton, geranium]
        moved, notes = E.tidy(edited, specs, site, plan, only={6})
        self.assertEqual(list(moved), [6])
        self.assertTrue(notes[0].startswith('Moved Croton '), notes)
        after = [dict(p) for p in edited]
        after[6].update(x=moved[6][0], z=moved[6][1])
        self.assertFalse(any(6 in n['items'] for n in E.review(after, specs, site, plan)))
        # A geranium next to the croton: only that geranium may move, the croton stays where they put it
        moved, _ = E.tidy(edited, specs, site, plan, only={1})
        self.assertLessEqual(set(moved), {1})
        # A plant with nothing wrong: nothing moves
        moved, notes = E.tidy(after, specs, site, plan, only={0})
        self.assertEqual(moved, {})
        self.assertEqual(notes, ['It already has room: nothing to move.'])

    def test_tidy_finds_a_tight_spot_the_ring_search_steps_over(self):
        """Browser finding 2026-11-22: in a packed engine design a palm dragged out of place found no spot at all
        (its old one only just fits); tidy now falls back to a fine search of the whole yard."""
        from unittest.mock import patch
        from apps.library import layout_engine as E
        croton = E.PlantSpec('croton', 'Croton', 300, 99, 1.0, E.spacing_for(1.8), mature=1.8)
        geranium = E.PlantSpec('ger', 'Geranium', 80, 99, 0.4, E.spacing_for(0.5), mature=0.5)
        site, plan = E.Site(10, 10), E.GardenPlan(lawn=('rect', 2.5, 7.5, 2.5, 7.5))
        edited = [{'plant_id': 'ger', 'x': 9.2, 'z': 3.0 + 0.8 * k} for k in range(6)] + [{'plant_id': 'croton', 'x': 9.1, 'z': 4.2}]
        with patch.object(E.Layout, 'find_spot', return_value=None):   # the coarse search misses everything
            moved, notes = E.tidy(edited, [croton, geranium], site, plan, only={6})
        self.assertEqual(list(moved), [6], notes)
        after = [dict(p) for p in edited]
        after[6].update(x=moved[6][0], z=moved[6][1])
        self.assertFalse(any(6 in n['items'] for n in E.review(after, [croton, geranium], site, plan)))
        self.assertLess(((moved[6][0] - 9.1) ** 2 + (moved[6][1] - 4.2) ** 2) ** 0.5, 3.0)   # near, not anywhere

    def test_review_endpoint_notes_and_tidy(self):
        from apps.library.models import InventoryItem
        palm = InventoryItem.objects.create(name='Christmas Palm', category='plant', unit_price=900, stock_quantity=5,
                                            real_world_size=4.0, mature_height=6.5)
        croton = InventoryItem.objects.create(name='Croton', category='plant', unit_price=200, stock_quantity=0,
                                              real_world_size=1.0)   # sold out: still checked, it's in their design
        plan = {'lawn': {'shape': 'rect', 'x0': 3.0, 'x1': 7.0, 'z0': 3.0, 'z1': 7.0}, 'entry': None,
                'beds': {'back': 3.0, 'side': 3.0, 'front': 3.0}, 'lawn_area': 16.0}
        body = {'lot_width': 10, 'lot_length': 10, 'garden_plan': plan, 'plants': [
            {'plant_id': palm.id, 'x': 2.5, 'z': 2.5, 'uid': 'p0'},
            {'plant_id': croton.id, 'x': 2.0, 'z': 2.2, 'uid': 'p1'},      # under the palm
            {'plant_id': croton.id, 'x': 5.0, 'z': 5.0, 'uid': 'p2'},      # on the lawn
            {'is_existing': True, 'type': 'structural_wall', 'x': 0, 'z': 0}]}
        r = self.client.post('/api/layout-review/', body, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        by_kind = {n['kind']: n for n in r.data['notes']}
        self.assertEqual(by_kind['spacing']['uids'], ['p0', 'p1'])
        self.assertEqual(by_kind['lawn']['uids'], ['p2'])
        self.assertNotIn('moves', r.data)
        tidy = self.client.post('/api/layout-review/', {**body, 'tidy': True}, format='json')
        self.assertEqual(tidy.status_code, 200, tidy.data)
        self.assertEqual({m['uid'] for m in tidy.data['moves']}, {'p1', 'p2'})   # the palm (tallest, fine) stays
        self.assertEqual(tidy.data['notes'], [])
        self.assertTrue(tidy.data['tidy_notes'][0].startswith('Moved 2 items'))
        # "Move apart" on one plant (its uid): only that one moves; the headlines come per uid
        self.assertEqual(by_kind['spacing']['short_by_uid'], {
            'p0': by_kind['spacing']['short_by_uid']['p0'], 'p1': by_kind['spacing']['short_by_uid']['p1']})
        self.assertTrue(by_kind['spacing']['short_by_uid']['p1'].startswith('Too close to the Christmas Palm'))
        self.assertNotIn('short', by_kind['spacing'])
        one = self.client.post('/api/layout-review/', {**body, 'tidy_uid': 'p1'}, format='json')
        self.assertEqual(one.status_code, 200, one.data)
        self.assertEqual([m['uid'] for m in one.data['moves']], ['p1'])
        self.assertTrue(one.data['tidy_notes'][0].startswith('Moved Croton'))
        self.assertEqual([n['kind'] for n in one.data['notes']], ['lawn'])   # p2 on the lawn was left alone
        gone = self.client.post('/api/layout-review/', {**body, 'tidy_uid': 'nope'}, format='json')
        self.assertEqual((gone.data['moves'], gone.data['tidy_notes']), ([], ['That plant is no longer in this design.']))
        for bad in ({**body, 'plants': 'x'}, {**body, 'lot_width': 0}, {**body, 'plants': [{'plant_id': 'a', 'x': 1, 'z': 1}]},
                    {**body, 'plants': [{'plant_id': palm.id, 'x': 'nan', 'z': 1}]}):
            self.assertEqual(self.client.post('/api/layout-review/', bad, format='json').status_code, 400, bad)


class CustomerEditPlaceTests(APITestCase):
    """AI Designer phase C: an item the customer adds goes where a designer would put it."""

    def test_place_one_follows_the_design_rules(self):
        import random
        from apps.library import layout_engine as E
        rng = random.Random(3)
        palm = E.PlantSpec('palm', 'Palm', 900, 99, 4.0, E.spacing_for(6.5), mature=6.5)
        croton = E.PlantSpec('croton', 'Croton', 300, 99, 1.0, E.spacing_for(1.8), mature=1.8)
        lily = E.PlantSpec('lily', 'Peace Lily', 250, 99, 0.6, 0.45, 'full_shade', 'high', mature=0.7)
        seat = E.PlantSpec('s', 'Bench', 300, 9, 0.8, E.SEAT_PAD, kind='seat')
        specs = [palm, croton, lily, seat]
        for case in range(25):
            site = E.Site(rng.uniform(6, 18), rng.uniform(6, 18))
            for style in E.STYLES:
                d = E.generate(style, specs[:3], site, 15000, seed=case)
                plan = E.GardenPlan.from_dict(d['garden_plan'])
                for spec in specs:
                    spot = E.place_one(d['plants'], specs, site, spec, plan, seed=case)
                    if spot is None:
                        continue
                    after = d['plants'] + [{'plant_id': spec.id, 'x': spot[0], 'z': spot[1]}]
                    new = len(after) - 1
                    self.assertEqual([n for n in E.review(after, specs, site, plan) if new in n['items']], [],
                                     (case, style, spec.name))
                    if spec is palm:
                        self.assertLessEqual(spot[1], E.tall_limit(site, plan) + 1e-6)
        # A full courtyard: no room is an answer, not a crash
        tiny = E.Site(2, 2)
        crowded = [{'plant_id': 'palm', 'x': 1.0, 'z': 1.0}]
        self.assertIsNone(E.place_one(crowded, specs, tiny, palm))

    def test_place_endpoint(self):
        from apps.library.models import InventoryItem
        palm = InventoryItem.objects.create(name='Christmas Palm', category='plant', unit_price=900, stock_quantity=2,
                                            real_world_size=4.0, mature_height=6.5, model_file='palm.glb')
        hidden = InventoryItem.objects.create(name='Old plant', category='plant', unit_price=100, stock_quantity=9,
                                              real_world_size=1.0, model_file='x.glb', is_active=False)
        body = {'lot_width': 10, 'lot_length': 10, 'garden_plan': None, 'plants': [], 'add': palm.id}
        r = self.client.post('/api/layout-place/', body, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['plant_id'], str(palm.id))
        self.assertTrue(0 <= r.data['x'] <= 10 and 0 <= r.data['z'] <= 10)
        two = [{'plant_id': palm.id, 'x': 2, 'z': 2}, {'plant_id': palm.id, 'x': 8, 'z': 2}]
        r = self.client.post('/api/layout-place/', {**body, 'plants': two}, format='json')
        self.assertEqual(r.status_code, 409)
        self.assertIn('in stock', r.data['error'])
        self.assertEqual(self.client.post('/api/layout-place/', {**body, 'add': hidden.id}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/layout-place/', {**body, 'add': 'x'}, format='json').status_code, 400)
        r = self.client.post('/api/layout-place/', {**body, 'lot_width': 2, 'lot_length': 2,
                                                    'plants': [{'plant_id': palm.id, 'x': 1, 'z': 1}]}, format='json')
        self.assertEqual(r.status_code, 409)
        self.assertIn('no room', r.data['error'])


class StudioFunnelTests(APITestCase):
    """Anonymous guest Studio funnel events + the office summary."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.url = '/api/funnel-events/'

    def _event(self, name, session='a1b2c3d4-0000-0000-0000-000000000001'):
        return self.client.post(self.url, {'name': name, 'session_id': session}, format='json')

    def test_events_are_anonymous_deduped_and_validated(self):
        from apps.library.models import FunnelEvent
        self.assertEqual(self._event('studio_opened').status_code, 204)
        self.assertEqual(self._event('studio_opened').status_code, 204)  # same tab again: not double-counted
        self.assertEqual(FunnelEvent.objects.count(), 1)
        self.assertEqual(self._event('hacked').status_code, 400)
        self.assertEqual(self._event('studio_opened', session='x').status_code, 400)

    def test_summary_shows_conversion_for_office_only(self):
        for i in range(4):
            self._event('studio_opened', session=f'session-000{i}')
        self._event('ai_teaser_clicked', session='session-0000')
        self._event('account_created', session='session-0000')
        self.assertIn(self.client.get('/api/funnel-events/summary/').status_code, (401, 403))

        admin = User.objects.create_user(username='office', password='pw', is_staff=True)
        from apps.library.models import StaffProfile
        StaffProfile.objects.create(user=admin, role='OFFICE_ADMIN')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(admin).access_token}')
        data = self.client.get('/api/funnel-events/summary/').data
        steps = {s['name']: s for s in data['steps']}
        self.assertEqual(steps['studio_opened']['count'], 4)
        self.assertEqual(steps['ai_teaser_clicked']['rate'], 25.0)
        self.assertEqual(data['conversion_rate'], 25.0)

    def test_summary_follows_the_visits_opened_in_the_period(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.models import FunnelEvent, StaffProfile
        self._event('studio_opened', session='session-new1')
        self._event('account_created', session='session-new1')
        self._event('signed_in', session='session-new1')          # same visit: one conversion, not two
        self._event('studio_opened', session='session-old1')
        FunnelEvent.objects.filter(session_id='session-old1').update(created_at=timezone.now() - timedelta(days=40))
        self._event('account_created', session='session-old1')   # opened before the period: not in it
        admin = User.objects.create_user(username='office2', password='pw', is_staff=True)
        StaffProfile.objects.create(user=admin, role='OFFICE_ADMIN')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(admin).access_token}')
        data = self.client.get('/api/funnel-events/summary/', {'days': 30}).data
        steps = {s['name']: s for s in data['steps']}
        self.assertEqual(steps['studio_opened']['count'], 1)
        self.assertEqual(steps['account_created']['count'], 1)   # not 2: the old visit isn't in the cohort
        self.assertEqual(data['converted'], 1)
        self.assertEqual(data['conversion_rate'], 100.0)          # was 300% when events were counted alone


class BudgetUseTests(APITestCase):
    """A design far under its budget because the customer's few, cheap picks fill the beds says so."""

    def setUp(self):
        from apps.library.models import InventoryItem
        self.user = User.objects.create_user(username='buyer', password='pw12345!')
        self.client.force_authenticate(self.user)
        self.cheap = InventoryItem.objects.create(name='Strelitzia', category='plant', unit_price=80, stock_quantity=200,
                                                  real_world_size=1.2)

    @patch.dict(os.environ, {'GOOGLE_API_KEY': '', 'GEMINI_API_KEY': ''})
    def test_cheap_picks_that_fill_the_beds_explain_the_unused_budget(self):
        r = self.client.post('/api/generate-layouts/', {
            'budget_min': 10000, 'budget_max': 25000, 'lot_width': 10, 'lot_length': 10, 'install': False,
            'preferred_plant_ids': [str(self.cheap.id)]}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            if d['design_name'] == 'Minimalist':
                continue                              # sparse by design: its own note
            self.assertLess(d['budget_use'], 0.6, d['design_name'])
            self.assertIn('Your chosen plants (Strelitzia) fill the planting beds', d['budget_note'])
            self.assertIn(f"₱{d['total_cost']:,.0f}", d['budget_note'])


class InstallScopeAndCapacityTests(APITestCase):
    """Planting into an existing garden (no ground work), variety in designs, and what a yard can hold."""

    def setUp(self):
        from apps.library.models import InventoryItem
        self.user = User.objects.create_user(username='buyer', password='pw12345!')
        self.client.force_authenticate(self.user)
        keys = patch.dict(os.environ, {'GOOGLE_API_KEY': '', 'GEMINI_API_KEY': ''})
        keys.start()
        self.addCleanup(keys.stop)
        for name, price, size, mature in [('Christmas Palm', 1200, 4.0, 6.5), ('Croton', 150, 1.0, 1.8),
                                          ('Strelitzia', 550, 1.2, 1.5), ('Geranium', 120, 0.4, 0.5),
                                          ('Peace Lily', 250, 0.6, 0.7)]:
            InventoryItem.objects.create(name=name, category='plant', unit_price=price, stock_quantity=200,
                                         real_world_size=size, mature_height=mature)
        self.body = {'budget_min': 50000, 'budget_max': 70000, 'lot_width': 10, 'lot_length': 10, 'install': True}

    def _lines(self, design):
        return {l['key']: l['amount'] for l in design['cost_breakdown']['lines']}

    def test_planting_into_an_existing_garden_has_no_ground_work(self):
        from apps.library.models import PricingSettings
        ps = PricingSettings.current()
        makeover = self.client.post('/api/generate-layouts/', self.body, format='json').data
        existing = self.client.post('/api/generate-layouts/', {**self.body, 'scope': 'existing'}, format='json').data
        self.assertEqual(existing['scope'], 'existing')
        for m, e in zip(makeover['designs'], existing['designs']):
            ml, el = self._lines(m), self._lines(e)
            self.assertIn('site_prep', ml)
            for key in ('site_prep', 'materials', 'turf'):
                self.assertNotIn(key, el, e['design_name'])
            plants = sum(r['quantity'] for r in e['plant_breakdown'] if r['category'] == 'plant')
            self.assertEqual(el['compost'], int(ps.compost_per_plant) * plants)
            self.assertLessEqual(e['cost_breakdown']['total'], e['target_budget'] + 2)
        sym = lambda d: next(x for x in d['designs'] if x['design_name'] == 'Symmetrical')
        self.assertLess(sym(existing)['total_cost'], sym(makeover)['total_cost'])
        tiny = self.client.post('/api/generate-layouts/', {**self.body, 'budget_min': 1000, 'budget_max': 1500,
                                                           'scope': 'existing'}, format='json')
        self.assertEqual(tiny.status_code, 400)
        self.assertIn('crew mobilisation alone', tiny.data['error'])
        self.assertEqual(self.client.post('/api/generate-layouts/', {**self.body, 'scope': 'repaint'},
                                          format='json').status_code, 400)

    def test_no_plant_takes_over_a_design(self):
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('g', 'Geranium', 677, 300, 0.4, E.spacing_for(0.5), mature=0.5),
                 E.PlantSpec('l', 'Peace Lily', 250, 300, 0.6, E.spacing_for(0.7), 'full_shade', mature=0.7),
                 E.PlantSpec('c', 'Croton', 35, 300, 1.0, E.spacing_for(1.8), mature=1.8),
                 E.PlantSpec('p', 'Palm', 500, 300, 4.0, 2.5, mature=6.5)]
        for seed in range(4):
            d = E.generate('Lush / Organic', specs, E.Site(10, 10), 400000, seed=seed)
            counts = {}
            for p in d['plants']:
                counts[p['plant_id']] = counts.get(p['plant_id'], 0) + 1
            n = sum(counts.values())
            self.assertGreaterEqual(n, 10)
            layer = {s.id: s.layer for s in specs}
            for pid, k in counts.items():   # trees and shrubs 40%, the low border may be massed to 50%
                share = E.MAX_SHARE_LOW if layer[pid] == 'low' else E.MAX_SHARE
                self.assertLessEqual(k, share * n + 1, (seed, counts))
        # A customer who chose two plants still gets full beds of them
        two = E.generate('Lush / Organic', specs[:2], E.Site(10, 10), 400000, seed=1)
        self.assertGreater(len(two['plants']), 20)

    def test_the_budget_picker_knows_what_the_yard_can_hold(self):
        r = self.client.get('/api/pricing/suggest/', {'area_sqm': 100, 'width': 10, 'length': 10, 'mode': 'plants'})
        self.assertEqual(r.status_code, 200)
        cap = r.data['capacity']
        self.assertGreater(cap['plants'], 10)
        self.assertGreater(cap['total'], cap['plant_cost'])                     # + delivery
        self.assertLessEqual(r.data['suggested']['high'], cap['total'] + 5000)    # never suggests more than fits
        makeover = self.client.get('/api/pricing/suggest/', {'area_sqm': 100, 'width': 10, 'length': 10, 'mode': 'install'}).data
        existing = self.client.get('/api/pricing/suggest/', {'area_sqm': 100, 'width': 10, 'length': 10, 'mode': 'install',
                                                             'scope': 'existing'}).data
        self.assertLess(existing['capacity']['total'], makeover['capacity']['total'])
        self.assertIsNone(self.client.get('/api/pricing/suggest/', {'area_sqm': 100}).data['capacity'])   # no size: none

    def test_sample_prices_command(self):
        from io import StringIO
        from django.core.management import call_command
        from apps.library.models import InventoryItem
        InventoryItem.objects.filter(name='Geranium').update(unit_price=677)
        out = StringIO()
        call_command('load_sample_prices', '--dry-run', stdout=out)
        self.assertEqual(InventoryItem.objects.get(name='Geranium').unit_price, 677)       # dry run: unchanged
        self.assertIn('Would change', out.getvalue())
        InventoryItem.objects.create(name='Volcanic rock', category='hardscape', unit_price=800, stock_quantity=5,
                                     real_world_size=0.6, model_file='volcanic_rock.glb')
        call_command('load_sample_prices', stdout=StringIO())
        self.assertEqual(InventoryItem.objects.get(name='Geranium').unit_price, 85)
        self.assertEqual(InventoryItem.objects.get(name='Croton').unit_price, 150)          # not in the list: unchanged
        # Small garden stones are added once, sharing the boulder's model, at ~20 cm and ₱30 each
        stones = InventoryItem.objects.get(name='Volcanic stones (small)')
        self.assertEqual((stones.unit_price, stones.model_file, stones.category), (30, 'volcanic_rock.glb', 'hardscape'))
        self.assertLess(stones.real_world_size, 0.35)
        self.assertFalse(InventoryItem.objects.filter(name='River stones (small)').exists())   # its boulder isn't in this catalog
        call_command('load_sample_prices', stdout=StringIO())
        self.assertEqual(InventoryItem.objects.filter(name='Volcanic stones (small)').count(), 1)   # not twice

    def test_sample_products_for_shipped_models(self):
        """Catalog models without a product (hibiscus, livistona, coral stone) get one, once, sized for the layout."""
        from io import StringIO
        from django.core.management import call_command
        from apps.library import layout_engine as E
        from apps.library.models import InventoryItem
        # The owner already made a product with the livistona model under their own name: left alone
        InventoryItem.objects.create(name='Anahaw', category='plant', unit_price=1200, stock_quantity=3,
                                     real_world_size=2.0, model_file='livistona.glb')
        call_command('load_sample_prices', stdout=StringIO())
        call_command('load_sample_prices', stdout=StringIO())
        hibiscus = InventoryItem.objects.get(name='Hibiscus')
        self.assertEqual((hibiscus.model_file, hibiscus.category, hibiscus.unit_price), ('hibiscus.glb', 'plant', 150))
        self.assertFalse(InventoryItem.objects.filter(name='Livistona palm').exists())
        self.assertEqual(InventoryItem.objects.filter(model_file='coral_stone.glb', category='hardscape').count(), 1)
        # A pruned shrub: the middle of the bed, not the tall back row
        spec = next(s for s in E.specs_from_inventory([hibiscus]) if s.id == str(hibiscus.id))
        self.assertEqual(spec.layer, 'mid')


class DesignShareTests(APITestCase):
    """Share links: only the owner makes or stops one; the public copy shows the garden, not private details."""

    def setUp(self):
        from apps.library.models import GardenDesign
        self.owner = User.objects.create_user(username='shareowner', password='pw', first_name='Maria')
        self.other = User.objects.create_user(username='shareother', password='pw')
        self.staff = User.objects.create_user(username='sharestaff', password='pw', is_staff=True)
        self.design = GardenDesign.objects.create(
            user=self.owner, name='Lush Tropical',
            placed_items=[{'plant_id': '24', 'x': 3.3, 'z': 5, 'rotation': 70, 'uid': 'p1', 'secret_note': 'gate code 1234'}],
            plant_breakdown=[{'plant_id': '24', 'name': 'Christmas Palm', 'quantity': 1, 'unit_price': 500, 'subtotal': 500}],
            dimensions={'width': 8, 'length': 12, 'photoCorners': [{'u': 0.1, 'v': 0.5}],
                        'gardenPlan': {'lawn': {'x': 0}}, 'customerEdits': {'notes': ['private']}},
            reference_image_url='/media/designs/yard.jpg',
            cost_estimate={'lines': [{'key': 'plants', 'label': 'Plants', 'amount': 500}]},
            total_cost=500,
        )
        self.url = f'/api/designs/{self.design.id}/share/'

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def test_owner_gets_one_link_and_asking_again_returns_the_same(self):
        self._as(self.owner)
        r1 = self.client.post(self.url)
        self.assertEqual(r1.status_code, 201, r1.data)
        self.assertEqual(r1.data['path'], f"/d/{r1.data['token']}")
        self.assertGreaterEqual(len(r1.data['token']), 12)
        r2 = self.client.post(self.url)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.data['token'], r1.data['token'])

    def test_nobody_else_can_share_it_not_even_the_office(self):
        for user in (self.other, self.staff):
            self._as(user)
            self.assertEqual(self.client.post(self.url).status_code, 404)
        self.client.credentials()
        self.assertEqual(self.client.post(self.url).status_code, 401)

    def test_anyone_with_the_link_sees_the_garden_without_private_details(self):
        self._as(self.owner)
        token = self.client.post(self.url).data['token']
        self.client.credentials()
        r = self.client.get(f'/api/shared-designs/{token}/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['X-Robots-Tag'], 'noindex')
        self.assertEqual(r.data['name'], 'Lush Tropical')
        self.assertEqual(r.data['lot'], {'width': 8, 'length': 12})
        self.assertEqual(r.data['plants'], [{'uid': 'p1', 'plant_id': '24', 'x': 3.3, 'z': 5, 'rotation': 70}])
        self.assertEqual(r.data['garden_plan'], {'lawn': {'x': 0}})
        self.assertEqual(r.data['plant_breakdown'][0]['name'], 'Christmas Palm')
        self.assertEqual(r.data['estimate_lines'], [{'label': 'Plants', 'amount': 500}])
        self.assertFalse(r.data['is_owner'])
        body = str(r.data)
        for private in ('yard.jpg', 'photoCorners', 'gate code', 'customerEdits', 'shareowner', 'Maria'):
            self.assertNotIn(private, body)

    def test_the_shared_copy_rebuilds_the_yard_without_what_the_customer_typed(self):
        self.design.placed_items = [{'plant_id': 'existing', 'x': 2, 'z': 3, 'r': 1.5, 'is_existing': True, 'label': "Lola's mango"}]
        self.design.dimensions = {**self.design.dimensions, 'siteSurvey': {
            'items': [{'kind': 'entry', 'x': 8, 'z': 6, 'edge': 'right', 'label': 'Gate by Aling Nena'},
                      {'kind': 'clear', 'x0': 0, 'z0': 9, 'x1': 2, 'z1': 12, 'label': 'Driveway'},
                      {'kind': 'clear', 'x0': 5, 'z0': 0, 'x1': 6, 'z1': 1, 'label': 'Dog house of Bantay'},
                      {'kind': 'keep', 'x': 2, 'z': 3, 'r': 1.5, 'label': "Lola's mango"}],
            'sun': {'facing': 135, 'house': 'two'}}}
        self.design.save()
        self._as(self.owner)
        token = self.client.post(self.url).data['token']
        self.client.credentials()
        r = self.client.get(f'/api/shared-designs/{token}/')
        self.assertEqual(r.data['plants'], [{'plant_id': 'existing', 'x': 2, 'z': 3, 'r': 1.5, 'is_existing': True}])
        self.assertEqual(r.data['site'], {
            'items': [{'kind': 'entry', 'x': 8, 'z': 6, 'edge': 'right'},
                      {'kind': 'clear', 'x0': 0, 'z0': 9, 'x1': 2, 'z1': 12, 'label': 'Driveway'},
                      {'kind': 'clear', 'x0': 5, 'z0': 0, 'x1': 6, 'z1': 1, 'label': 'Other'}],
            'outline': None, 'sun': {'house': 'two'}})
        # (the timestamps are left out: their microseconds can contain "135" by chance)
        body = str({k: v for k, v in r.data.items() if k not in ('priced_at', 'shared_at')})
        for private in ('Nena', 'Bantay', 'Lola', 'facing', '135'):
            self.assertNotIn(private, body)

    def test_views_count_visitors_but_not_the_owner(self):
        from apps.library.models import DesignShare
        self._as(self.owner)
        token = self.client.post(self.url).data['token']
        self.assertTrue(self.client.get(f'/api/shared-designs/{token}/').data['is_owner'])
        self.client.credentials()
        self.client.get(f'/api/shared-designs/{token}/')
        self.client.get(f'/api/shared-designs/{token}/')
        self.assertEqual(DesignShare.objects.get(token=token).view_count, 2)

    def test_stopping_the_share_breaks_the_link_and_a_new_share_gets_a_new_link(self):
        self._as(self.owner)
        token = self.client.post(self.url).data['token']
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.client.credentials()
        self.assertEqual(self.client.get(f'/api/shared-designs/{token}/').status_code, 404)
        self._as(self.owner)
        r = self.client.post(self.url)
        self.assertEqual(r.status_code, 201)
        self.assertNotEqual(r.data['token'], token)

    def test_unknown_link(self):
        self.assertEqual(self.client.get('/api/shared-designs/nope-not-real/').status_code, 404)


class DesignProposalTests(APITestCase):
    """The PDF proposal: owner only, a real 3-page PDF, pictures checked and stripped of GPS."""

    def setUp(self):
        from apps.library.models import GardenDesign, InventoryItem
        self.owner = User.objects.create_user(username='propowner', password='pw', first_name='Ana', last_name='Cruz')
        self.other = User.objects.create_user(username='propother', password='pw')
        self.palm = InventoryItem.objects.create(name='Christmas Palm', category='plant', unit_price=500, stock_quantity=5,
                                                 planting_height=1.2, mature_height=5, mature_spread=2, established_spread=1.5,
                                                 years_to_mature=8)
        self.bench = InventoryItem.objects.create(name='Bench', category='furniture', unit_price=3000, stock_quantity=2, real_world_size=1.6)
        self.design = GardenDesign.objects.create(
            user=self.owner, name='Lush <Tropical> & Co',
            placed_items=[{'plant_id': str(self.palm.id), 'x': 2, 'z': 3}, {'plant_id': str(self.bench.id), 'x': 5, 'z': 9},
                          {'plant_id': 'background_perimeter', 'x': 5, 'z': 1, 'is_existing': True}],
            plant_breakdown=[{'plant_id': str(self.palm.id), 'name': 'Christmas Palm', 'quantity': 1, 'unit_price': 500, 'subtotal': 500},
                             {'plant_id': str(self.bench.id), 'name': 'Bench', 'quantity': 1, 'unit_price': 3000, 'subtotal': 3000}],
            dimensions={'width': 8, 'length': 12, 'gardenPlan': {'lawn': {'shape': 'ellipse', 'cx': 4, 'cz': 6, 'rx': 2, 'rz': 3},
                                                                 'entry': {'x0': 3.4, 'x1': 4.6, 'z0': 9, 'z1': 12}}},
            cost_estimate={'lines': [{'key': 'plants', 'label': 'Plants', 'amount': 3500}, {'key': 'labour', 'label': 'Labour', 'amount': 900}]},
            total_cost=4400,
        )
        self.url = f'/api/designs/{self.design.id}/proposal/'

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _jpeg(self, gps=False, size=(400, 300)):
        import io
        from PIL import Image
        img = Image.new('RGB', size, (90, 140, 60))
        out = io.BytesIO()
        if gps:
            exif = Image.Exif()
            exif[0x8825] = {1: 'N', 2: (14.0, 5.0, 0.0)}   # GPSInfo
            img.save(out, 'JPEG', exif=exif)
        else:
            img.save(out, 'JPEG')
        out.seek(0)
        out.name = 'pic.jpg'
        return out

    def test_owner_gets_a_three_page_pdf(self):
        self._as(self.owner)
        r = self.client.post(self.url, {'render': self._jpeg()}, format='multipart')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertIn('-proposal.pdf', r['Content-Disposition'])
        body = r.content
        self.assertTrue(body.startswith(b'%PDF'))
        self.assertEqual(body.count(b'/Type /Page\n') + body.count(b'/Type /Page '), 3)

    def test_works_without_pictures_and_with_before_after(self):
        self._as(self.owner)
        self.assertEqual(self.client.post(self.url, {}, format='multipart').status_code, 200)
        r = self.client.post(self.url, {'photo_before': self._jpeg(), 'photo_after': self._jpeg()}, format='multipart')
        self.assertEqual(r.status_code, 200)

    def test_only_the_owner(self):
        self._as(self.other)
        self.assertEqual(self.client.post(self.url, {}, format='multipart').status_code, 404)
        self.client.credentials()
        self.assertEqual(self.client.post(self.url, {}, format='multipart').status_code, 401)

    def test_rejects_a_file_that_is_not_a_picture(self):
        import io
        self._as(self.owner)
        bad = io.BytesIO(b'not an image at all')
        bad.name = 'x.jpg'
        r = self.client.post(self.url, {'render': bad}, format='multipart')
        self.assertEqual(r.status_code, 400)

    def test_pictures_lose_their_gps_and_are_resized(self):
        from PIL import Image
        import io
        from apps.library.proposal import clean_picture
        src = self._jpeg(gps=True, size=(4000, 3000))
        src.size = len(src.getvalue())
        self.assertIn(0x8825, Image.open(io.BytesIO(src.getvalue())).getexif())
        data, w, h = clean_picture(src)
        self.assertEqual((w, h), (1800, 1350))
        self.assertNotIn(0x8825, Image.open(io.BytesIO(data)).getexif())

    def test_expired_prices_still_build(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.library.proposal import build_proposal
        pdf = build_proposal(self.design, self.owner, {}, now=timezone.now() + timedelta(days=60))
        self.assertTrue(pdf.startswith(b'%PDF'))


class BookedDesignLockTests(APITestCase):
    """design_lock.py: a booked design is the crew's build reference, so it stays the version that was booked."""

    def setUp(self):
        from apps.library.models import GardenDesign, StaffProfile
        self.customer = User.objects.create_user(username='lockcust', password='pw')
        self.other = User.objects.create_user(username='lockother', password='pw')
        self.office = User.objects.create_user(username='lockoffice', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='lockcrew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.design = GardenDesign.objects.create(
            user=self.customer, name='Tropical Retreat', total_cost=60000,
            placed_items=[{'id': 1, 'plant_id': '24', 'x': 2, 'z': 3, 'position': {'x': 0, 'y': 0, 'z': 0}}],
            plant_breakdown=[{'plant_id': '24', 'name': 'Christmas Palm', 'quantity': 1, 'unit_price': 500, 'subtotal': 500}],
            cost_estimate={'lines': []}, reference_image_url='/media/designs/yard.jpg',
            dimensions={'width': 8, 'length': 12})
        self.url = f'/api/designs/{self.design.id}/'

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _book(self, design_id=None, user=None):
        self._as(user or self.customer)
        return self.client.post('/api/bookings/', {
            'service_type': 'consultation', 'scheduled_date': '2027-02-01',
            'design': design_id or self.design.id, 'address': QUEZON_ADDRESS,
        }, format='json')

    def test_customer_edits_and_deletes_freely_until_booked(self):
        self._as(self.customer)
        self.assertFalse(self.client.get(self.url).data['locked'])
        r = self.client.patch(self.url, {'name': 'Renamed'}, format='json')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)

    def test_booking_locks_the_design_for_the_customer(self):
        booking = self._book()
        self.assertEqual(booking.status_code, status.HTTP_201_CREATED, booking.data)
        detail = self.client.get(self.url).data
        self.assertTrue(detail['locked'])
        self.assertEqual(detail['locked_for']['booking'], booking.data['id'])
        self.assertTrue(next(d for d in self.client.get('/api/designs/').data if d['id'] == self.design.id)['locked'])

        r = self.client.patch(self.url, {'name': 'Sneaky change'}, format='json')
        self.assertEqual(r.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(r.data['locked'])
        self.assertIn('Save it as a new design', r.data['error'])
        r = self.client.patch(f'{self.url}items/1/', {'rotation_y': 90}, format='json')
        self.assertEqual(r.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_409_CONFLICT)
        self.design.refresh_from_db()
        self.assertEqual(self.design.name, 'Tropical Retreat')

        # The way out: an unbooked copy with everything the original had
        copy = self.client.post(f'{self.url}duplicate/')
        self.assertEqual(copy.status_code, status.HTTP_201_CREATED)
        self.assertFalse(copy.data['locked'])
        self.assertEqual(copy.data['plant_breakdown'], self.design.plant_breakdown)
        self.assertEqual(copy.data['reference_image_url'], self.design.reference_image_url)
        self.assertEqual(self.client.patch(f"/api/designs/{copy.data['id']}/", {'name': 'Mine'}, format='json').status_code,
                         status.HTTP_200_OK)

    def test_cancelling_the_booking_unlocks_it(self):
        booking_id = self._book().data['id']
        self.assertEqual(self.client.delete(f'/api/bookings/{booking_id}/').status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(self.client.get(self.url).data['locked'])
        self.assertEqual(self.client.patch(self.url, {'name': 'Free again'}, format='json').status_code, status.HTTP_200_OK)

    def test_office_can_adjust_a_booked_design_and_it_is_logged_but_not_delete_it(self):
        from apps.library.models import ActivityLog
        booking_id = self._book().data['id']
        self._as(self.office)
        r = self.client.patch(self.url, {'name': 'Adjusted after site visit'}, format='json')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertTrue(ActivityLog.objects.filter(action='booked_design_changed', details__booking=booking_id).exists())
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_409_CONFLICT)

    def test_crew_can_view_but_never_change_a_job_design(self):
        from apps.library.models import ServiceBooking
        booking = ServiceBooking.objects.get(id=self._book().data['id'])
        booking.assigned_crew.add(self.crew)
        self._as(self.crew)
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.patch(self.url, {'name': 'x'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.delete(self.url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(f'{self.url}items/1/', {'rotation_y': 90}, format='json').status_code,
                         status.HTTP_403_FORBIDDEN)

    def test_customer_cannot_book_someone_elses_design(self):
        r = self._book(user=self.other)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('design', r.data)
        # A design id that doesn't exist is an error too (it used to book quietly without a design)
        self.assertEqual(self._book(design_id=999999).status_code, status.HTTP_400_BAD_REQUEST)

    def test_customer_can_switch_design_only_while_pending(self):
        from apps.library.models import GardenDesign, ServiceBooking
        second = GardenDesign.objects.create(user=self.customer, name='Zen Garden')
        booking_id = self._book().data['id']
        url = f'/api/bookings/{booking_id}/'
        self.assertEqual(self.client.patch(url, {'design': second.id}, format='json').status_code, status.HTTP_200_OK)
        self.assertFalse(self.client.get(self.url).data['locked'])   # the first one is free again
        ServiceBooking.objects.filter(id=booking_id).update(status='Preparing')
        r = self.client.patch(url, {'design': self.design.id}, format='json')
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('design', r.data)


class DesignReviewTests(APITestCase):
    """design_review.py: the office sends the adjusted design, the customer approves that exact version."""

    def setUp(self):
        from apps.library.models import GardenDesign, InventoryItem, ServiceBooking, StaffProfile, ProjectTracker
        self.customer = User.objects.create_user(username='revcust', password='pw')
        self.other = User.objects.create_user(username='revother', password='pw')
        self.office = User.objects.create_user(username='revoffice', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='revcrew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.palm = InventoryItem.objects.create(name='Christmas Palm', category='plant', unit_price=500, stock_quantity=10)
        self.fern = InventoryItem.objects.create(name='Boston Fern', category='plant', unit_price=150, stock_quantity=10)
        self.design = GardenDesign.objects.create(
            user=self.customer, name='Tropical Retreat', total_cost=60000,
            placed_items=[{'plant_id': str(self.palm.id), 'x': 2, 'z': 3}, {'plant_id': str(self.palm.id), 'x': 5, 'z': 3}],
            plant_breakdown=[{'plant_id': str(self.palm.id), 'name': 'Christmas Palm', 'quantity': 2, 'unit_price': 500, 'subtotal': 1000}],
            dimensions={'width': 8, 'length': 12})
        self.booking = ServiceBooking.objects.create(user=self.customer, service_type='consultation',
                                                     scheduled_date='2027-02-01', design=self.design)
        self.booking.assigned_crew.add(self.crew)
        ProjectTracker.objects.create(booking=self.booking, total_price=60000, remaining_balance=60000)
        self.url = f'/api/bookings/{self.booking.id}/design-review/'

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _review(self):
        return self.client.get(f'/api/bookings/{self.booking.id}/').data['design_review']

    def _office_edit(self, **data):
        self._as(self.office)
        r = self.client.patch(f'/api/designs/{self.design.id}/', data, format='json')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        return r

    def test_full_round_send_changes_adjust_resend_approve(self):
        from apps.library.models import Notification, ProjectTracker
        self._as(self.customer)
        self.assertEqual(self._review()['state'], 'draft')

        # Office adjusts after the site visit (a Studio save: placed items only) and sends it
        self._office_edit(placed_items=[{'productId': self.palm.id, 'position': {'x': 0, 'z': 0}},
                                        {'productId': self.fern.id, 'position': {'x': 1, 'z': 1}}])
        self.design.refresh_from_db()
        self.assertEqual(self.design.revision, 2)
        self.assertEqual({r['name']: r['quantity'] for r in self.design.plant_breakdown},
                         {'Christmas Palm': 1, 'Boston Fern': 1})   # recounted, not the old list
        r = self.client.post(self.url, {'step': 'send', 'note': 'Moved the palm away from the water pipe.'}, format='json')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['design_review']['state'], 'sent')
        self.assertTrue(Notification.objects.filter(user=self.customer, kind='design_sent',
                                                    link=f'/my-bookings?review={self.booking.id}').exists())
        self.assertEqual(self.client.post(self.url, {'step': 'send'}, format='json').status_code, 400)  # already waiting

        # Customer asks for changes
        self._as(self.customer)
        self.assertEqual(self.client.post(self.url, {'step': 'changes', 'note': ''}, format='json').status_code, 400)
        r = self.client.post(self.url, {'step': 'changes', 'note': 'Can we keep two palms?'}, format='json')
        self.assertEqual(r.data['design_review']['state'], 'changes')
        self.assertTrue(Notification.objects.filter(user=self.office, kind='design_changes').exists())

        # Office adjusts again and resends; customer approves exactly that version
        self._office_edit(placed_items=[{'productId': self.palm.id, 'position': {'x': 0, 'z': 0}},
                                        {'productId': self.palm.id, 'position': {'x': 2, 'z': 0}}])
        self.assertEqual(self.client.post(self.url, {'step': 'send'}, format='json').status_code, 200)
        self._as(self.customer)
        review = self._review()
        self.assertEqual(review['state'], 'sent')
        r = self.client.post(self.url, {'step': 'approve', 'revision': review['revision']}, format='json')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['design_review']['state'], 'approved')
        self.assertEqual(r.data['design_review']['approved_revision'], 3)
        self.assertEqual(ProjectTracker.objects.get(booking=self.booking).status, 'DESIGN_APPROVED')
        self.assertTrue(Notification.objects.filter(user=self.crew, kind='design_approved').exists())

    def test_approving_a_version_that_changed_since_it_was_opened_fails(self):
        self._as(self.office)
        self.client.post(self.url, {'step': 'send'}, format='json')
        self._as(self.customer)
        seen = self._review()['revision']
        self._office_edit(dimensions={'width': 9, 'length': 12})
        self._as(self.customer)
        self.assertEqual(self._review()['state'], 'changed')
        r = self.client.post(self.url, {'step': 'approve', 'revision': seen}, format='json')
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_changing_an_approved_design_needs_approval_again_but_a_rename_does_not(self):
        self._as(self.office)
        self.client.post(self.url, {'step': 'approved_in_person', 'note': 'Signed at the site visit'}, format='json')
        self._as(self.customer)
        self.assertEqual(self._review()['state'], 'approved')
        self.assertTrue(self._review()['approved_in_person'])
        self._office_edit(name='Tropical Retreat (final)')
        self._as(self.customer)
        self.assertEqual(self._review()['state'], 'approved')
        self._office_edit(total_cost=65000)
        self._as(self.customer)
        self.assertEqual(self._review()['state'], 'changed')

    def test_who_may_do_what(self):
        self._as(self.customer)
        self.assertEqual(self.client.post(self.url, {'step': 'send'}, format='json').status_code, 403)
        self.assertEqual(self.client.post(self.url, {'step': 'approved_in_person', 'note': 'x'}, format='json').status_code, 403)
        self.assertEqual(self.client.post(self.url, {'step': 'approve', 'revision': 1}, format='json').status_code, 400)  # nothing sent
        self._as(self.crew)
        self.assertEqual(self.client.post(self.url, {'step': 'send'}, format='json').status_code, 403)
        self.assertEqual(self.client.post(self.url, {'step': 'approve', 'revision': 1}, format='json').status_code, 403)
        self._as(self.other)
        self.assertEqual(self.client.post(self.url, {'step': 'approve', 'revision': 1}, format='json').status_code, 404)
        self._as(self.office)
        self.assertEqual(self.client.post(self.url, {'step': 'approved_in_person', 'note': ''}, format='json').status_code, 400)

    def test_design_and_contract_stage_waits_for_approval(self):
        self._as(self.office)
        url = f'/api/bookings/{self.booking.id}/update_milestone/'
        r = self.client.patch(url, {'phase': 'design_contract', 'completion_pct': 100}, format='json')
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("hasn't approved", r.data['error'])
        self.client.post(self.url, {'step': 'approved_in_person', 'note': 'Agreed on site'}, format='json')
        r = self.client.patch(url, {'phase': 'design_contract', 'completion_pct': 100}, format='json')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)


class DesignItemsTests(APITestCase):
    """design_items.lot_items: Studio items (centred, radians) come out in lot metres and degrees like AI items."""

    def test_studio_and_ai_items_share_one_shape(self):
        import math
        from apps.library.design_items import lot_items
        from apps.library.models import GardenDesign
        design = GardenDesign(dimensions={'width': 8, 'length': 12}, placed_items=[
            {'plant_id': '5', 'x': 2, 'z': 3, 'rotation': 45, 'uid': 'a'},
            {'is_existing': True, 'x': 1, 'z': 1},
            {'product_id': 7, 'position': {'x': -4, 'y': 0, 'z': 6}, 'rotation': {'x': 0, 'y': math.pi / 2, 'z': 0}},
            {'productId': 9, 'position': {'x': 0, 'y': 0, 'z': 0}},
            'junk',
        ])
        items = lot_items(design)
        self.assertEqual(items[0], {'plant_id': '5', 'x': 2, 'z': 3, 'rotation': 45, 'uid': 'a'})
        self.assertTrue(items[1]['is_existing'])
        self.assertEqual(items[2], {'plant_id': '7', 'x': 0.0, 'z': 12.0, 'rotation': 90.0})
        self.assertEqual(items[3], {'plant_id': '9', 'x': 4.0, 'z': 6.0, 'rotation': 0.0})
        self.assertEqual(len(items), 4)


# ─── Move to Render: /media redirect, link rewrite, media copy, row counts ───────────────────────

class RenderMoveTests(APITestCase):
    """Helpers for moving off PythonAnywhere: uploads in R2, old links kept working, data checked."""

    OLD = 'https://old.pythonanywhere.com/media/'

    def test_media_redirect_points_at_storage_and_refuses_odd_paths(self):
        from django.http import Http404
        from django.test import RequestFactory
        from apps.library import media_redirect as mr
        request = RequestFactory().get('/media/thumbnails/a.jpg')
        with patch.object(mr.default_storage, 'url', return_value='https://pub-media.r2.dev/thumbnails/a.jpg') as url:
            r = mr.media_redirect(request, 'thumbnails/a.jpg')
        url.assert_called_once_with('thumbnails/a.jpg')
        self.assertEqual((r.status_code, r['Location']), (302, 'https://pub-media.r2.dev/thumbnails/a.jpg'))
        for bad in ('../db.sqlite3', 'a/../../b', '/etc/passwd', 'a//b', r'a\b', 'thumbnails/'):
            with self.assertRaises(Http404, msg=bad):
                mr.media_redirect(request, bad)

    def test_design_image_upload_returns_the_storages_address(self):
        user = User.objects.create_user(username='refup', password='pw')
        self.client.force_authenticate(user)
        from PIL import Image
        buf = io.BytesIO()
        Image.new('RGB', (40, 30), 'green').save(buf, format='JPEG')
        upload = SimpleUploadedFile('yard.jpg', buf.getvalue(), content_type='image/jpeg')
        with self.settings(MEDIA_ROOT=tempfile.mkdtemp(prefix='design-ref-')):
            r = self.client.post('/api/upload-design-image/', {'image': upload}, format='multipart')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertRegex(r.data['url'], r'^http://testserver/media/design_refs/ref_\d+_[0-9a-f]{8}\.jpg$')

    @override_settings(R2_MEDIA_PUBLIC_URL='https://pub-media.r2.dev')
    def test_rewrite_old_media_urls_dry_run_then_apply(self):
        from django.core.management import call_command
        from apps.library.models import GardenDesign
        design = GardenDesign.objects.create(
            name='D', total_cost=1, reference_image_url=self.OLD + 'design_refs/ref_1.jpg',
            depth_data={'depth_map_url': '/media/depth_maps/d.png', 'photo': self.OLD + 'gardens/g.jpg'})
        other = GardenDesign.objects.create(name='Untouched', total_cost=1, reference_image_url='/media/x.jpg')
        out = io.StringIO()
        call_command('rewrite_old_media_urls', old=self.OLD, stdout=out)
        design.refresh_from_db()
        self.assertTrue(design.reference_image_url.startswith(self.OLD))          # dry run changes nothing
        self.assertIn('1 row(s) would change', out.getvalue())
        call_command('rewrite_old_media_urls', old=self.OLD, apply=True, stdout=io.StringIO())
        design.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(design.reference_image_url, 'https://pub-media.r2.dev/design_refs/ref_1.jpg')
        self.assertEqual(design.depth_data, {'depth_map_url': '/media/depth_maps/d.png',   # short links: redirected
                                             'photo': 'https://pub-media.r2.dev/gardens/g.jpg'})
        self.assertEqual(other.reference_image_url, '/media/x.jpg')

    def test_rewrite_old_media_urls_needs_a_full_media_address(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command('rewrite_old_media_urls', old='pythonanywhere.com', stdout=io.StringIO())

    def test_copy_media_to_r2_copies_photos_and_moves_server_models(self):
        from pathlib import Path
        from django.core.files.storage import FileSystemStorage
        from django.core.management import call_command
        from apps.library.management.commands import copy_media_to_r2 as cmd
        src = Path(tempfile.mkdtemp(prefix='old-media-'))
        (src / 'thumbnails').mkdir()
        (src / 'thumbnails' / 'fern.jpg').write_bytes(b'jpg')
        (src / 'models').mkdir()
        (src / 'models' / 'fern.glb').write_bytes(b'glTF-fern')
        admin = User.objects.create_superuser(username='mover', password='pw')
        server_model = UploadedModel.objects.create(label='Fern', category='plant', file_name='fern.glb',
                                                    size_bytes=9, storage='server', uploaded_by=admin)
        bucket = FileSystemStorage(location=tempfile.mkdtemp(prefix='fake-media-bucket-'))
        ok = MagicMock(status_code=200)
        with override_settings(MEDIA_ON_R2=True, R2_MEDIA_BUCKET='media-bucket', **R2_TEST), \
                patch.object(cmd, 'default_storage', bucket), patch.object(cmd.requests, 'put', return_value=ok) as put:
            call_command('copy_media_to_r2', source=str(src), stdout=io.StringIO())   # dry run
            self.assertFalse(bucket.exists('thumbnails/fern.jpg'))
            put.assert_not_called()
            call_command('copy_media_to_r2', source=str(src), apply=True, stdout=io.StringIO())
            call_command('copy_media_to_r2', source=str(src), apply=True, stdout=io.StringIO())   # again: no-op
        self.assertEqual(bucket.open('thumbnails/fern.jpg').read(), b'jpg')
        self.assertFalse(bucket.exists('models/fern.glb'))          # models go to the models bucket, not here
        self.assertEqual(put.call_count, 1)
        self.assertIn('/models-bucket/models/fern.glb?', put.call_args.args[0])
        self.assertEqual(put.call_args.kwargs['data'], b'glTF-fern')
        server_model.refresh_from_db()
        self.assertEqual(server_model.storage, 'r2')

    def test_copy_media_to_r2_refuses_without_r2(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        with override_settings(MEDIA_ON_R2=False), self.assertRaises(CommandError):
            call_command('copy_media_to_r2', source=tempfile.mkdtemp(), stdout=io.StringIO())


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class DesignPreviewTests(APITestCase):
    """Design card pictures (design_preview.py): owner or office only, cleaned and shrunk, never a 'change'."""

    def setUp(self):
        from apps.library.models import GardenDesign
        self.owner = User.objects.create_user(username='prevowner', password='pw')
        self.other = User.objects.create_user(username='prevother', password='pw')
        self.office = User.objects.create_user(username='prevoffice', password='pw', is_staff=True)
        self.design = GardenDesign.objects.create(user=self.owner, name='Front yard', placed_items=[],
                                                  dimensions={'width': 10, 'length': 8}, revision=3)
        self.url = f'/api/designs/{self.design.id}/preview/'

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _png(self, size=(1600, 1000)):
        from PIL import Image
        buf = io.BytesIO()
        Image.new('RGBA', size, (40, 160, 90, 255)).save(buf, format='PNG')
        return SimpleUploadedFile('shot.png', buf.getvalue(), content_type='image/png')

    def test_owner_sets_a_small_clean_jpeg_without_touching_edited_date(self):
        from PIL import Image
        before = self.design.updated_at
        self._as(self.owner)
        r = self.client.post(self.url, {'image': _photo_with_gps('shot.jpg'), 'revision': 3}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['preview_url'].endswith('.jpg'))
        self.design.refresh_from_db()
        self.assertEqual(self.design.updated_at, before)   # a picture is not an edit
        self.assertEqual((self.design.revision, self.design.preview_revision), (3, 3))
        with Image.open(self.design.preview.path) as img:
            self.assertEqual(img.format, 'JPEG')
            self.assertNotIn(0x8825, img.getexif())   # no GPS or other metadata kept

    def test_big_picture_is_shrunk_and_old_file_removed(self):
        import os
        from PIL import Image
        self._as(self.owner)
        self.client.post(self.url, {'image': self._png()}, format='multipart')
        self.design.refresh_from_db()
        first = self.design.preview.path
        with Image.open(first) as img:
            self.assertLessEqual(img.width, 800)
            self.assertLessEqual(img.height, 500)
        self.client.post(self.url, {'image': self._png((400, 250))}, format='multipart')
        self.design.refresh_from_db()
        self.assertNotEqual(self.design.preview.path, first)
        self.assertFalse(os.path.exists(first))

    def test_revision_from_the_future_or_missing_falls_back(self):
        self._as(self.owner)
        self.client.post(self.url, {'image': self._png(), 'revision': 99}, format='multipart')
        self.design.refresh_from_db()
        self.assertEqual(self.design.preview_revision, 3)

    def test_not_a_picture_is_refused(self):
        self._as(self.owner)
        r = self.client.post(self.url, {'image': SimpleUploadedFile('x.jpg', b'<html>hi</html>')}, format='multipart')
        self.assertEqual(r.status_code, 400)
        r = self.client.post(self.url, {}, format='multipart')
        self.assertEqual(r.status_code, 400)

    def test_only_owner_or_office(self):
        self._as(self.other)
        self.assertEqual(self.client.post(self.url, {'image': self._png()}, format='multipart').status_code, 404)
        self._as(self.office)
        self.assertEqual(self.client.post(self.url, {'image': self._png()}, format='multipart').status_code, 200)
        self.client.credentials()
        self.assertEqual(self.client.post(self.url, {'image': self._png()}, format='multipart').status_code, 401)

    def test_listed_with_the_design_and_deleted_with_it(self):
        import os
        self._as(self.owner)
        self.client.post(self.url, {'image': self._png()}, format='multipart')
        rows = self.client.get('/api/designs/').data
        rows = rows.get('results', rows) if isinstance(rows, dict) else rows
        row = next(d for d in rows if d['id'] == self.design.id)
        self.assertTrue(row['preview_url'])
        self.assertEqual(row['preview_revision'], 3)
        self.design.refresh_from_db()
        path = self.design.preview.path
        self.assertEqual(self.client.delete(f'/api/designs/{self.design.id}/').status_code, 204)
        self.assertFalse(os.path.exists(path))

    def test_crew_on_the_job_can_open_the_design_but_not_change_its_picture(self):
        from apps.library.models import ServiceBooking, StaffProfile
        crew = User.objects.create_user(username='prevcrew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=crew, role='FIELD_CREW')
        booking = ServiceBooking.objects.create(user=self.owner, service_type='Softscape', scheduled_date='2026-12-01',
                                                design=self.design)
        booking.assigned_crew.add(crew)
        self._as(crew)
        self.assertEqual(self.client.get(f'/api/designs/{self.design.id}/').status_code, 200)
        self.assertEqual(self.client.post(self.url, {'image': self._png()}, format='multipart').status_code, 403)


class DesignPreviewOnCloudStorageTests(APITestCase):
    """Same pictures when uploads live in R2 (prod.py S3Storage): full https links, no files on this disk.
    Django's InMemoryStorage stands in for the bucket (no network)."""

    def setUp(self):
        from django.conf import settings as dj
        from apps.library.models import GardenDesign
        self._storage = override_settings(STORAGES={
            'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage',
                        'OPTIONS': {'base_url': 'https://pub-test.r2.dev/'}},
            'staticfiles': dj.STORAGES['staticfiles'],
        })
        self._storage.enable()
        self.addCleanup(self._storage.disable)
        self.owner = User.objects.create_user(username='cloudowner', password='pw')
        self.design = GardenDesign.objects.create(user=self.owner, name='Cloud yard', placed_items=[],
                                                  dimensions={'width': 10, 'length': 8})
        self.url = f'/api/designs/{self.design.id}/preview/'
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.owner).access_token}')

    def _png(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new('RGB', (1200, 750), (40, 160, 90)).save(buf, format='PNG')
        return SimpleUploadedFile('shot.png', buf.getvalue(), content_type='image/png')

    def test_link_is_the_buckets_own_and_replacing_removes_the_old_object(self):
        from django.core.files.storage import default_storage
        r = self.client.post(self.url, {'image': self._png()}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['preview_url'].startswith('https://pub-test.r2.dev/design_previews/'), r.data)
        self.design.refresh_from_db()
        first = self.design.preview.name
        self.assertTrue(default_storage.exists(first))
        rows = self.client.get('/api/designs/').data
        rows = rows.get('results', rows) if isinstance(rows, dict) else rows
        self.assertEqual(next(d for d in rows if d['id'] == self.design.id)['preview_url'], r.data['preview_url'])
        self.client.post(self.url, {'image': self._png()}, format='multipart')
        self.design.refresh_from_db()
        self.assertNotEqual(self.design.preview.name, first)
        self.assertFalse(default_storage.exists(first))
        self.assertTrue(default_storage.exists(self.design.preview.name))
        self.assertEqual(self.client.delete(f'/api/designs/{self.design.id}/').status_code, 204)
        self.assertFalse(default_storage.exists(self.design.preview.name))


class BedLayoutTests(APITestCase):
    """Budget-sized beds (2026-12-01): on a tight budget each style may use smaller beds (no side beds; Lush a
    fuller, round-cornered lawn) so the beds it plants are covered, never at the cost of spending the budget."""

    setUp = designer_setup

    def _groundcover(self):
        from apps.library.models import InventoryItem
        InventoryItem.objects.create(id=60, name='Mani-mani', category='plant', is_groundcover=True, unit_price=180,
                                     stock_quantity=300, real_world_size=0.15, sunlight='full_sun')
        InventoryItem.objects.create(id=61, name='Asiatic jasmine', category='plant', is_groundcover=True, unit_price=240,
                                     stock_quantity=300, real_world_size=0.15, sunlight='full_shade')

    def _post(self, body):
        from django.core.cache import cache
        cache.clear()
        r = self.client.post(self.url, body, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        return {d['design_name']: d for d in r.data['designs']}

    def _tight_budget(self, w, l):
        """The smallest budget the server suggests for this yard (whatever the price list): a tight one."""
        from django.core.cache import cache
        cache.clear()
        r = self.client.post(self.url, {'budget': 100, 'lot_width': w, 'lot_length': l, 'preferred_plant_ids': []},
                             format='json')
        self.assertEqual(r.status_code, 400, r.data)
        return int(r.data['min_budget'])

    @staticmethod
    def _bare(d, area):
        plan = d['garden_plan']
        paths = sum((p['x1'] - p['x0']) * (p['z1'] - p['z0']) for p in plan.get('paths') or [])
        beds = area - (plan.get('lawn_area') or 0) - paths
        return beds - sum(g['area_sqm'] for g in d.get('groundcover') or [])

    # ── the engine: every layout is a valid garden ───────────────────────────
    def test_every_layout_gives_valid_designs_and_round_trips(self):
        import random
        from apps.library import layout_engine as E
        rng = random.Random(7)
        base = [('1', 'Palm', 900, 6.0, 'full_sun', 'moderate'), ('2', 'Croton', 300, 1.5, 'partial_shade', 'moderate'),
                ('3', 'Lily', 250, 0.6, 'full_shade', 'high'), ('4', 'Lantana', 150, 0.5, 'full_sun', 'low')]
        for case in range(16):
            specs = [E.PlantSpec(i, n, p, rng.randint(2, 40), h, E.spacing_for(h), sun, water, mature=h)
                     for i, n, p, h, sun, water in base]
            site = E.Site(rng.uniform(6, 22), rng.uniform(6, 22))
            budget = rng.choice([3000, 12000, 40000])
            for style in E.STYLES:
                for layout in E.layouts_for(style, site):
                    d = E.generate(style, specs, site, budget, seed=case, layout=layout)
                    plan = E.GardenPlan.from_dict(d['garden_plan'])
                    self.assertEqual(plan, E.garden_plan(style, site, specs, case, layout=layout), (case, style, layout))
                    self.assertEqual(plan.layout, layout if plan.lawn else 'normal')
                    self.assertEqual(E.check(d['plants'], specs, site, budget, plan), [], (case, style, layout))
                    if plan.lawn:
                        self.assertGreaterEqual(plan.lawn_area(), E.MIN_OPEN ** 2 - 0.5, (case, style, layout))
                        if 'no_sides' in layout:
                            self.assertEqual(plan.side, 0.0)
            # The AI path: repair works on a chosen (non-normal) plan
            plan = E.garden_plan('Lush / Organic', site, specs, case, layout='fuller_no_sides')
            messy = [{'plant_id': rng.choice('1234'), 'x': rng.uniform(0, site.width), 'z': rng.uniform(0, site.length),
                      'rotation': 0} for _ in range(25)]
            fixed, _ = E.repair(messy, specs, site, budget, seed=case, plan=plan)
            self.assertEqual(E.check(fixed, specs, site, budget, plan), [], (case, 'repair'))

    def test_the_rounded_lawn_is_measured_exactly(self):
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('p', 'Palm', 900, 9, 6.0, E.spacing_for(6.0), mature=6.0)]
        plan = E.garden_plan('Lush / Organic', E.Site(12, 12.6), specs, layout='fuller')
        self.assertEqual(plan.lawn[0], 'rect')
        self.assertGreater(plan.corner, 0)
        _, x0, x1, z0, z1 = plan.lawn
        self.assertAlmostEqual(plan.depth_inside((x0 + x1) / 2, z0 + 0.5), 0.5, places=6)   # along a side: a rectangle
        self.assertLess(plan.depth_inside(x0 + 0.1, z0 + 0.1), 0)                          # the corner itself is bed
        # Its area by counting 5 cm cells matches lawn_area (the quote's turf m²)
        nx, nz, n = round((x1 - x0) / 0.05), round((z1 - z0) / 0.05), 0
        sx, sz = (x1 - x0) / nx, (z1 - z0) / nz
        bare = E.GardenPlan(lawn=plan.lawn, corner=plan.corner)
        for i in range(nx):
            for j in range(nz):
                n += bare.depth_inside(x0 + (i + 0.5) * sx, z0 + (j + 0.5) * sz) > 0
        self.assertAlmostEqual(n * sx * sz, bare.lawn_area(), delta=0.15)
        # Saved and opened again: the same plan (the corner and the layout travel with it)
        self.assertEqual(E.GardenPlan.from_dict(plan.to_dict()), plan)
        self.assertEqual(plan.to_dict()['lawn']['r'], plan.corner)
        # An old saved plan (no corner, no layout) opens as before
        old = E.garden_plan('Symmetrical', E.Site(12, 12.6), specs).to_dict()
        self.assertNotIn('layout', old)
        self.assertEqual((E.GardenPlan.from_dict(old).corner, E.GardenPlan.from_dict(old).layout), (0.0, 'normal'))

    def test_which_layouts_each_style_may_use(self):
        from apps.library import layout_engine as E
        site = E.Site(12, 12.6)
        self.assertEqual(E.layouts_for('Symmetrical', site), ('normal', 'no_sides'))    # the house-side border stays
        self.assertEqual(E.layouts_for('Minimalist', site), ('normal', 'no_sides'))
        self.assertEqual(E.layouts_for('Lush / Organic', site), ('normal', 'no_sides', 'fuller', 'fuller_no_sides'))
        # A side the customer wants screened keeps its bed
        screened = E.Site(12, 12.6, rules=E.SiteRules(screens=(('left', 2.0, 9.0),)))
        self.assertEqual(E.layouts_for('Symmetrical', screened), ('normal',))
        self.assertEqual(E.layouts_for('Lush / Organic', screened), ('normal', 'fuller'))
        # 'fuller' is Lush's own: other styles read it as their normal / no-sides layout
        self.assertEqual(E.garden_plan('Symmetrical', site, layout='fuller').layout, 'normal')
        self.assertEqual(E.garden_plan('Minimalist', site, layout='fuller_no_sides').layout, 'no_sides')

    def test_a_shaped_yard_quotes_the_lawn_it_draws(self):
        from apps.library.models import PricingSettings
        shape = [{'x': 0, 'z': 0}, {'x': 10, 'z': 0}, {'x': 10, 'z': 7, 'house': True}, {'x': 6, 'z': 7, 'house': True},
                 {'x': 6, 'z': 12, 'house': True}, {'x': 0, 'z': 12}]
        turf = float(PricingSettings.current().turf_per_sqm)
        designs = self._post({**self.valid, 'preferred_plant_ids': [], 'site_survey': {'items': [], 'outline': shape}})
        for d in designs.values():
            line = next((x for x in d['cost_estimate']['lines'] if x['key'] == 'turf'), {'amount': 0})
            self.assertAlmostEqual(line['amount'], (d['garden_plan']['lawn_area'] or 0) * turf, delta=turf,
                                   msg=d['design_name'])


class SpecimenUpgradeTests(APITestCase):
    """A budget bigger than the full beds can take (2026-12-01): the garden's trees and shrubs at specimen size."""

    setUp = designer_setup
    _post = BedLayoutTests._post
    _tight_budget = BedLayoutTests._tight_budget

    def _offer_specimens(self):
        from apps.library.models import InventoryItem
        InventoryItem.objects.filter(id=1).update(specimen_price=3000, specimen_height=2.5)   # Oak (tall)
        InventoryItem.objects.filter(id=3).update(specimen_price=2400, specimen_height=3.0)   # Palm (tall)
        InventoryItem.objects.filter(id=4).update(specimen_price=600, specimen_height=0.4)    # Rose (low: stays standard)

    def _body(self, budget, **extra):
        return {'budget_min': budget // 2, 'budget_max': budget, 'lot_width': 10, 'lot_length': 12,
                'preferred_plant_ids': [], **extra}

    def test_a_big_budget_plants_specimens_and_quotes_them_within_budget(self):
        self._offer_specimens()
        budget = self._tight_budget(10, 12) * 4
        upgraded = 0
        for name, d in self._post(self._body(budget)).items():
            sizes = {}
            for p in d['plants']:
                sizes.setdefault(str(p['plant_id']), set()).add(p.get('size', ''))
            self.assertTrue(all(len(s) == 1 for s in sizes.values()), (name, sizes))        # a species all one size
            self.assertNotIn('specimen', sizes.get('4', set()), name)                       # the low border stays standard
            spec = [p for p in d['plants'] if p.get('size') == 'specimen']
            lines = [r for r in d['plant_breakdown'] if r.get('size') == 'specimen']
            self.assertEqual(sum(r['quantity'] for r in lines), len(spec), name)            # priced as specimens
            self.assertTrue(all(r['name'].endswith('specimen size') for r in lines), name)
            self.assertLessEqual(d['total_cost'], budget * 1.02, name)                      # never over budget
            if spec:
                upgraded += 1
                self.assertTrue(any(a.startswith('Your budget is more than these beds hold') for a in d['adjustments']))
        self.assertGreaterEqual(upgraded, 1)

    def test_only_money_the_beds_left_unspent_buys_specimens(self):
        from apps.library import garden_ai, layout_engine as E
        from apps.library.models import InventoryItem, PricingSettings
        from apps.library.pricing import installed_price
        self._offer_specimens()
        ps = PricingSettings.current()
        items = {str(i.id): i for i in InventoryItem.objects.all()}
        specs = {s.id: s for s in E.specs_from_inventory(items.values())}
        prices = {k: installed_price(ps, i) for k, i in items.items()}
        plants = lambda: [{'plant_id': '3', 'x': 2, 'z': 1}, {'plant_id': '3', 'x': 8, 'z': 1}, {'plant_id': '4', 'x': 5, 'z': 9}]
        spent = sum(prices[p['plant_id']] for p in plants())
        # Spends 95% of its plant budget: nothing to upgrade with
        d = {'plants': plants(), 'budget_note': None}
        self.assertIsNone(garden_ai._specimen_upgrade(d, int(spent / 0.95), specs, items, prices, ps, 'makeover'))
        self.assertFalse([p for p in d['plants'] if p.get('size')])
        from apps.library.pricing import SPECIMEN, labour_rate, layer_for, layer_of
        palm = items['3']
        pair = 2 * int(palm.specimen_price - palm.unit_price
                       + labour_rate(ps, layer_for(palm, SPECIMEN)) - labour_rate(ps, layer_of(palm)))
        # Enough left for the pair: both palms go up together; the rose (low) stays standard
        d = {'plants': plants(), 'budget_note': 'The planting beds are full…'}
        note = garden_ai._specimen_upgrade(d, spent + pair + 100, specs, items, prices, ps, 'makeover')
        self.assertEqual([p.get('size', '') for p in d['plants']], ['specimen', 'specimen', ''])
        self.assertIn('Palm Tree (3 m at planting)', note)
        self.assertIsNone(d['budget_note'])   # the budget is used now
        # One peso short of the whole pair: neither palm (a pair stays matched)
        budget = spent + pair - 1
        self.assertGreater(pair - 1, garden_ai.SPECIMEN_FROM * budget)   # (enough left over to try)
        d = {'plants': plants(), 'budget_note': None}
        self.assertIsNone(garden_ai._specimen_upgrade(d, budget, specs, items, prices, ps, 'makeover'))
        self.assertFalse([p for p in d['plants'] if p.get('size')])

    def test_no_specimens_on_a_plants_only_order(self):
        self._offer_specimens()
        budget = self._tight_budget(10, 12) * 4
        for d in self._post(self._body(budget, install=False)).values():     # specimens are crew-planted
            self.assertFalse([p for p in d['plants'] if p.get('size') == 'specimen'], d['design_name'])


class LawnGardenTests(APITestCase):
    """The lawn garden (2026-12-01): on a small budget, grass over the whole yard and each plant or group in its own
    mulched bed (plant_beds.py, the same maths as the 3D view's plantBeds.js), no groundcover."""

    setUp = designer_setup
    _groundcover = BedLayoutTests._groundcover
    _post = BedLayoutTests._post
    _tight_budget = BedLayoutTests._tight_budget

    # -- the beds round the plants --------------------------------------------
    def test_beds_round_plants(self):
        import math
        from apps.library import plant_beds as B
        # One shrub mid-yard: a round bed about its spread + margin (the blur rounds the edge a little)
        self.assertAlmostEqual(B.bed_area([(5, 5, 1.0)], 10, 10), math.pi * (0.5 + B.MARGIN) ** 2, delta=0.25)
        # A tree's bed is a ring at most RING_MAX across its centre; the Studio's own beds (ring None) aren't capped
        self.assertAlmostEqual(B.bed_area([(5, 5, 5.0)], 10, 10), math.pi * B.RING_MAX ** 2, delta=0.6)
        self.assertGreater(B.bed_area([(5, 5, 5.0)], 10, 10, ring=None), 15)
        # Two shrubs close together share one bed (no grass strip between them)
        apart = B.bed_area([(3, 5, 1.0), (7, 5, 1.0)], 10, 10)
        close = B.bed_area([(4.5, 5, 1.0), (5.6, 5, 1.0)], 10, 10)
        self.assertLess(close, apart)
        # No grass strip a mower can't cut against the wall: a bed ~0.45 m off the wall runs to it; ~1 m off, it doesn't
        self.assertGreater(B.bed_area([(1.0, 5, 0.6)], 10, 10), B.bed_area([(1.0, 5, 0.6)], 10, 10, ring=None) + 0.2)
        self.assertAlmostEqual(B.bed_area([(1.6, 5, 0.6)], 10, 10), B.bed_area([(1.6, 5, 0.6)], 10, 10, ring=None),
                               places=2)
        # A small patch of lawn cut off from the rest (a corner closed in by two rows of plants) becomes bed
        rows = [(x / 2, 1.6, 0.6) for x in range(1, 20)] + [(1.6, z / 2, 0.6) for z in range(1, 20)]
        free = B.bed_area(rows, 10, 10, ring=None)
        self.assertGreater(B.bed_area(rows, 10, 10), free + 0.5)
        # A shaped yard: no bed outside it
        self.assertLess(B.bed_area([(9, 9, 1.0)], 10, 10, [(0, 0), (10, 0), (0, 10)]), 0.01)
        self.assertEqual(B.bed_area([], 10, 10), 0.0)

    def test_bed_edge_is_where_bed_meets_lawn(self):
        """Metres of bed edging a lawn garden would take (plantBeds.js edgeLength): round a bed, not along the wall."""
        import math
        from apps.library import plant_beds as B
        area, edge = B.bed_area([(5, 5, 1.0)], 10, 10, edge=True)
        self.assertAlmostEqual(edge, 2 * math.sqrt(math.pi * area), delta=0.6)   # a round bed: its circumference
        _, two = B.bed_area([(2.5, 5, 1.0), (7.5, 5, 1.0)], 10, 10, edge=True)
        self.assertAlmostEqual(two, 2 * edge, delta=0.3)
        # A border run up to the wall has no edging along the wall: about one long side instead of two
        _, walled = B.bed_area([(1.0, z / 2, 0.6) for z in range(4, 17)], 10, 10, edge=True)
        _, free = B.bed_area([(5.0, z / 2, 0.6) for z in range(4, 17)], 10, 10, edge=True)
        self.assertLess(walled, free * 0.7)
        self.assertEqual(B.bed_area([], 10, 10, edge=True), (0.0, 0.0))

    def test_a_fully_planted_design_offers_edging_only_while_priced(self):
        """A big budget leaves money the beds can't use: say so (room_left) and offer what it could add, never add it."""
        from apps.library.models import PricingSettings
        self._groundcover()
        budget = self._tight_budget(12, 12.6) * 8
        body = {'budget_min': budget // 2, 'budget_max': budget, 'lot_width': 12, 'lot_length': 12.6, 'preferred_plant_ids': []}
        ps = PricingSettings.current()
        ps.edging_per_m = 150
        ps.save()
        spare = [d for d in self._post(body).values() if d.get('room_left')]
        self.assertTrue(spare)
        for d in spare:
            name = d['design_name']
            self.assertAlmostEqual(d['room_left'], d['target_budget'] - d['total_cost'], delta=1, msg=name)
            offer = next(u for u in d['upgrades'] if u['kind'] == 'edging')
            self.assertEqual(offer['metres'], round(d['garden_plan']['edge_m'], 1), name)
            self.assertGreater(offer['metres'], 1, name)
            self.assertGreaterEqual(offer['cost'], int(offer['metres'] * 150), name)   # all in: fee (and VAT) on top
            self.assertNotIn('edging', {l['key'] for l in d['cost_estimate']['lines']}, name)   # offered, not added
        ps.edging_per_m = 0
        ps.save()
        for d in self._post(body).values():
            self.assertFalse(any(u['kind'] == 'edging' for u in d.get('upgrades') or []), d['design_name'])

    def test_features_offered_are_ones_that_fit_and_change_the_garden(self):
        """A seat first, then the bigger rocks, all within the money left; stones sold by the piece only if nothing else fits."""
        from apps.library import garden_ai
        from apps.library.models import InventoryItem, PricingSettings
        item = lambda i, cat, name: InventoryItem(id=i, category=cat, name=name)  # noqa: E731
        pool = [(item(1, 'hardscape', 'Pebble'), 30), (item(2, 'hardscape', 'Mossy rock'), 650),
                (item(3, 'furniture', 'Bench'), 3500), (item(4, 'furniture', 'Pergola set'), 90000),
                (item(5, 'hardscape', 'Coral stone'), 500)]
        offer = lambda left: next(u for u in garden_ai._upgrades(  # noqa: E731
            {'garden_plan': {}, 'plants': [], 'room_left': left}, PricingSettings.current(), False, 'makeover', {}, pool)
            if u['kind'] == 'features')
        self.assertEqual(offer(10000), {'kind': 'features', 'names': ['Bench', 'Mossy rock', 'Coral stone'], 'more': 0,
                                        'from': 500})
        self.assertEqual(offer(100)['names'], ['Pebble'])

    # -- the engine -----------------------------------------------------------
    def test_the_plan_is_placed_like_a_bed_layout_and_drawn_as_lawn(self):
        from apps.library import layout_engine as E
        specs = [E.PlantSpec('1', 'Palm', 900, 9, 6.0, E.spacing_for(6.0), mature=6.0),
                 E.PlantSpec('2', 'Croton', 300, 40, 1.5, E.spacing_for(1.5))]
        site = E.Site(12, 12.6)
        for style in E.STYLES:
            plan = E.garden_plan(style, site, specs, layout=f'{E.LAWN_GARDEN}/normal')
            base = E.garden_plan(style, site, specs, layout='normal')
            self.assertEqual((plan.layout, plan.lawn, plan.back), (E.LAWN_GARDEN, base.lawn, base.back), style)
            d = E.generate(style, specs, site, 12000, layout=f'{E.LAWN_GARDEN}/normal')
            self.assertEqual(E.check(d['plants'], specs, site, 12000, plan), [], style)
            self.assertIn('lawn garden', d['reasoning'], style)
            # The views get no lawn shape (grass everywhere but the beds round the plants); edits plant freely
            gp = d['garden_plan']
            self.assertEqual((gp['lawn'], gp['layout'], gp['lawn_area']), (None, E.LAWN_GARDEN, None), style)
            self.assertIsNone(E.GardenPlan.from_dict(gp).lawn)
        # Plain 'lawn_garden' places as the style's smallest beds
        self.assertEqual(E.garden_plan('Symmetrical', site, specs, layout=E.LAWN_GARDEN).side,
                         E.garden_plan('Symmetrical', site, specs, layout='no_sides').side)

    # -- the endpoint ---------------------------------------------------------
    def test_a_small_budget_gets_a_lawn_garden_priced_as_drawn(self):
        from apps.library import layout_engine as E, plant_beds
        from apps.library.models import InventoryItem, PricingSettings
        self._groundcover()
        # Groundcover dear enough that a tight budget covers well under half of the beds (mostly bare mulch)
        InventoryItem.objects.filter(is_groundcover=True).update(unit_price=900)
        budget = self._tight_budget(12, 12.6)
        designs = self._post({'budget_min': budget // 2, 'budget_max': budget, 'lot_width': 12, 'lot_length': 12.6,
                              'preferred_plant_ids': []})
        items = {str(i.id): i for i in InventoryItem.objects.all()}
        turf = float(PricingSettings.current().turf_per_sqm)
        lawn_gardens = [d for d in designs.values() if d['garden_plan'].get('layout') == E.LAWN_GARDEN]
        self.assertTrue(lawn_gardens, {s: d['garden_plan'].get('layout') for s, d in designs.items()})
        for d in lawn_gardens:
            name = d['design_name']
            self.assertFalse(d.get('groundcover'), name)
            self.assertFalse(any('Groundcover' in n for n in d['adjustments']), name)
            self.assertTrue(any('lawn garden' in n for n in d['adjustments']), name)
            # Lawn = the yard less the beds round its plants, and that is the turf on the quote
            # (these test plants have no spreads: their planting distance stands in, as in the 3D view)
            spacing = {sp.id: sp.spacing for sp in E.specs_from_inventory(items.values(), keep_all=True)}
            beds = plant_beds.design_bed_area(d['plants'], items, 12, 12.6, spacing=spacing)
            self.assertAlmostEqual(d['garden_plan']['lawn_area'], round(151.2 - beds, 1), delta=0.11, msg=name)
            self.assertGreater(d['garden_plan']['lawn_area'], 151.2 * 0.5, name)
            line = next(x for x in d['cost_estimate']['lines'] if x['key'] == 'turf')
            self.assertAlmostEqual(line['amount'], d['garden_plan']['lawn_area'] * turf, delta=turf)
            self.assertLessEqual(d['total_cost'], budget * 1.02, name)   # never over the budget

    def test_every_budget_is_a_lawn_garden_and_more_money_never_fewer_plants(self):
        from apps.library import layout_engine as E
        self._groundcover()
        budget = self._tight_budget(12, 12.6)
        counts = {}
        for k in (1, 3, 8):
            for d in self._post({'budget_min': budget * k // 2, 'budget_max': budget * k, 'lot_width': 12,
                                 'lot_length': 12.6, 'preferred_plant_ids': []}).values():
                self.assertEqual(d['garden_plan'].get('layout'), E.LAWN_GARDEN, (k, d['design_name']))
                self.assertFalse(d.get('groundcover'), (k, d['design_name']))
                self.assertLessEqual(d['total_cost'], budget * k * 1.02, (k, d['design_name']))
                n = sum(1 for p in d['plants'] if not p.get('is_existing'))
                self.assertGreaterEqual(n, counts.get(d['design_name'], 0), (k, d['design_name']))
                counts[d['design_name']] = n
