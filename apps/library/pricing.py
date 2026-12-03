"""
Rate-card pricing — one place that turns a garden into a price.

  GET   /api/pricing/            anyone: current rates (shop delivery fee, estimate basis)
  PATCH /api/pricing/            office admin: update rates (clears the "sample rates" flag)
  POST  /api/pricing/estimate/   anyone: {items: [{product_id, quantity}], area_sqm, lawn_sqm?, new_lawn?, scope?, install?} → estimate
  GET   /api/pricing/quick/      anyone: ?area_sqm&fullness&mode → estimate for a typical planting of that yard

An estimate is built from transparent lines:
  plants (catalog prices) + planting/placing labour (per item, by size)
  + ground work, by scope:
      makeover  the full garden: site preparation (per m²), soil & mulch on the beds, turf on a new lawn
      existing  planting into the customer's existing garden: compost & soil per planting hole, no ground work
  + mobilisation
  → subtotal + design & project management fee (%) → minimum project charge → VAT (if registered)
Shown as a range (± estimate_range_percent): the final price is confirmed after site inspection.

Every installed estimate also carries `work`: the quantities of work (plants by size, m² of prep, beds and turf,
metres of edging, features) and the crew-hours they take at the rate card's work rates, plus `duration`: about how
many working days with the crew size its lot suggests (capstone panel revision 4). Bookings re-price those hours with
today's rates and their real crew (duration.py).
"""
import math
from decimal import ROUND_HALF_UP, Decimal

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from .layout_engine import PlantSpec, spacing_for
from .models import InventoryItem, PricingSettings

RATE_FIELDS = [
    'planting_tall', 'planting_mid', 'planting_low', 'install_other', 'site_prep_per_sqm', 'materials_per_sqm',
    'turf_per_sqm', 'compost_per_plant', 'edging_per_m', 'mobilization_fee', 'design_fee_percent', 'minimum_project',
    'estimate_range_percent', 'vat_percent', 'shipping_fee', 'cod_max_amount', 'downpayment_percent',
] + [
    # Work rates (crew-hours) for the project length: work_hours() below, duration.py
    'hours_tall', 'hours_mid', 'hours_low', 'hours_groundcover_per_sqm', 'hours_other', 'hours_prep_per_sqm',
    'hours_beds_per_sqm', 'hours_turf_per_sqm', 'hours_edging_per_m', 'productive_hours_per_day',
]
MAKEOVER, EXISTING = 'makeover', 'existing'
SCOPES = (MAKEOVER, EXISTING)
PERCENT_FIELDS = {'design_fee_percent', 'estimate_range_percent', 'vat_percent', 'downpayment_percent'}
# Work rates are hours, not pesos: (lowest, highest)
WORK_LIMITS = {f: (Decimal(0), Decimal(24)) for f in RATE_FIELDS if f.startswith('hours_')}
WORK_LIMITS['productive_hours_per_day'] = (Decimal(1), Decimal(12))


def _peso(value):
    return int(Decimal(value).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def rate_snapshot(ps=None):
    ps = ps or PricingSettings.current()
    data = {f: float(getattr(ps, f)) for f in RATE_FIELDS}
    data.update(vat_registered=ps.vat_registered, service_area=ps.service_area, is_sample=ps.is_sample,
                updated_at=ps.updated_at)
    return data


SMALL_STONE = 0.35          # m: hardscape smaller than this is a small garden stone (sold by the dozen), not a boulder
STONE_LABOUR_SHARE = Decimal('0.2')   # placing a small stone takes a fifth of the work of setting a boulder


def is_small_stone(item):
    # (a rock: a small pot or garden light under 35 cm is not a stone)
    return (item.category == 'hardscape' and float(item.real_world_size or 1.0) < SMALL_STONE
            and (getattr(item, 'feature_type', '') or 'rock') == 'rock')


def layer_of(item):
    """Size class of an inventory item: plants by mature height; groundcover 'groundcover' (per m²); small garden stones
    'stone'; anything else 'other'."""
    if getattr(item, 'is_groundcover', False):
        return 'groundcover'
    if is_small_stone(item):
        return 'stone'
    if item.category != 'plant':
        return 'other'
    height = float(item.real_world_size or 1.0)
    return PlantSpec('', '', 0, 0, height, spacing_for(height)).layer


def labour_rate(ps, layer):
    if layer == 'stone':
        return (ps.install_other * STONE_LABOUR_SHARE).quantize(Decimal('0.01'))
    if layer == 'groundcover':
        return ps.planting_low   # per m²: about nine plugs, quick to plant
    return {'tall': ps.planting_tall, 'mid': ps.planting_mid, 'low': ps.planting_low}.get(layer, ps.install_other)


def ground_areas(area_sqm, lawn_sqm=0, new_lawn=True):
    """
    (prepared m², bed m², new-turf m²) for a garden of area_sqm with an open lawn of lawn_sqm.
    Beds get soil, compost and mulch; a new lawn gets turf; keeping the existing grass leaves the
    lawn untouched (no site preparation or turf there). No lawn: the whole area is beds (as before).
    """
    area = max(0.0, float(area_sqm or 0))
    lawn = min(area, max(0.0, float(lawn_sqm or 0)))
    beds = area - lawn
    return (area if new_lawn else beds), beds, (lawn if new_lawn else 0.0)


def fixed_costs(ps, area_sqm, lawn_sqm=0, new_lawn=True, scope=MAKEOVER):
    """Costs that don't depend on what is planted. Planting into an existing garden: mobilisation only
    (its compost is per planting hole, in installed_price)."""
    if scope == EXISTING:
        return Decimal(ps.mobilization_fee)
    prepared, beds, turf = (Decimal(str(round(a, 2))) for a in ground_areas(area_sqm, lawn_sqm, new_lawn))
    return ps.site_prep_per_sqm * prepared + ps.materials_per_sqm * beds + ps.turf_per_sqm * turf + ps.mobilization_fee


def plant_budget_from_all_in(budget, area_sqm, ps=None, lawn_sqm=0, new_lawn=True, scope=MAKEOVER):
    """
    How much of an all-in budget is left for plants *including their planting labour*,
    after VAT, the design fee, the ground work for this scope, and mobilisation.
    """
    ps = ps or PricingSettings.current()
    budget = Decimal(str(budget))
    if ps.vat_registered:
        budget /= (1 + ps.vat_percent / 100)
    budget /= (1 + ps.design_fee_percent / 100)
    return max(0, int(budget - fixed_costs(ps, area_sqm, lawn_sqm, new_lawn, scope)))


def compost_for(ps, item, scope):
    """Compost & soil for one planting hole: plants going into an existing garden (no bed-wide soil)."""
    return (ps.compost_per_plant if scope == EXISTING and item.category == 'plant' and not getattr(item, 'is_groundcover', False)
            else Decimal(0))


def installed_price(ps, item, scope=MAKEOVER):
    """Catalog price + the labour to plant/place it (+ its planting-hole compost when planting into an
    existing garden) — what one more plant really costs."""
    return int(item.unit_price + labour_rate(ps, layer_of(item)) + compost_for(ps, item, scope))


# ─── Specimen size ────────────────────────────────────────────────────────────
# A customer may have a plant planted as a SPECIMEN: bigger nursery stock at InventoryItem.specimen_price,
# planted by our crew (installed jobs only; same stock count). In a count of items, a specimen line's key is
# "<id>:specimen" (line_key); a plain "<id>" is the standard size. A specimen key on an item that no longer
# offers the size is priced as standard.
SPECIMEN = 'specimen'


def line_key(pid, size=''):
    return f'{pid}:{SPECIMEN}' if size == SPECIMEN else str(pid)


def split_key(key):
    """'12:specimen' → ('12', 'specimen'); '12' → ('12', '')."""
    pid, _, size = str(key).partition(':')
    return pid, (SPECIMEN if size == SPECIMEN else '')


def offers_specimen(item):
    return (item.category == 'plant' and not getattr(item, 'is_groundcover', False)
            and bool(getattr(item, 'specimen_price', None)) and bool(getattr(item, 'specimen_height', None)))


def size_of(item, size):
    """The size actually sold: 'specimen' only when the item offers it."""
    return SPECIMEN if size == SPECIMEN and offers_specimen(item) else ''


def unit_price_for(item, size=''):
    return item.specimen_price if size_of(item, size) else item.unit_price


def layer_for(item, size=''):
    """Labour size class: a specimen is planted at its own (bigger) size, so it may cost a taller class."""
    if not size_of(item, size):
        return layer_of(item)
    height = max(float(item.real_world_size or 1.0), float(item.specimen_height))
    return PlantSpec('', '', 0, 0, height, spacing_for(height)).layer


def line_name(item, size=''):
    return f'{item.name} — specimen size' if size_of(item, size) else item.name


CATEGORY_ORDER = {'plant': 0, 'hardscape': 1, 'furniture': 2}


def _ordered(lines):
    """Plants first, then garden features (rocks, then seating) — how every list shows them."""
    return sorted(lines, key=lambda l: CATEGORY_ORDER.get(l.get('category'), 3))


# ── Work and time ──

WORK_LAYERS = ('tall', 'mid', 'low', 'groundcover', 'stone', 'other')
DURATION_SPREAD = 1.25   # the long end of a range: weather, soil and site surprises add about a quarter


def work_quantities(counts, items_by_id, area_sqm, lawn_sqm=0, new_lawn=True, scope=MAKEOVER, edging_m=0):
    """What the crew has to do: {tall, mid, low, groundcover (m²), stone, other, prepared_sqm, beds_sqm, turf_sqm,
    edging_m}. Planting into an existing garden has no ground work."""
    work = dict.fromkeys(WORK_LAYERS, 0)
    for key, qty in counts.items():
        pid, size = split_key(key)
        item = items_by_id.get(pid)
        if item is not None and qty > 0:
            work[layer_for(item, size_of(item, size))] += qty
    prepared, beds, turf = ground_areas(area_sqm, lawn_sqm, new_lawn) if scope != EXISTING else (0.0, 0.0, 0.0)
    work.update(prepared_sqm=round(prepared, 1), beds_sqm=round(beds, 1), turf_sqm=round(turf, 1),
                edging_m=round(max(0.0, float(edging_m or 0)), 1))
    return work


def work_hours(work, ps=None):
    """Crew-hours for a work block, at the rate card's work rates."""
    ps = ps or PricingSettings.current()
    n = lambda key: float((work or {}).get(key) or 0)   # noqa: E731
    r = lambda field: float(getattr(ps, field))         # noqa: E731
    hours = (n('tall') * r('hours_tall') + n('mid') * r('hours_mid') + n('low') * r('hours_low')
             + n('groundcover') * r('hours_groundcover_per_sqm')
             + n('other') * r('hours_other') + n('stone') * r('hours_other') * float(STONE_LABOUR_SHARE)
             + n('prepared_sqm') * r('hours_prep_per_sqm') + n('beds_sqm') * r('hours_beds_per_sqm')
             + n('turf_sqm') * r('hours_turf_per_sqm') + n('edging_m') * r('hours_edging_per_m'))
    return round(hours, 1)


def crew_size_for(area_sqm):
    """The crew a lot usually gets (the office's crew suggestion, BookingQueue crewRecommendation)."""
    area = float(area_sqm or 0)
    if not area:
        return 2
    return 1 if area < 100 else 2 if area <= 200 else 3


def days_for(crew_hours, crew_count, ps=None):
    """Working days for this much work: {crew_hours, crew_count, low, high}, or None when there is no work."""
    ps = ps or PricingSettings.current()
    per_day = max(1, int(crew_count or 1)) * float(ps.productive_hours_per_day)
    if not crew_hours or crew_hours <= 0 or per_day <= 0:
        return None
    exact = crew_hours / per_day
    low = max(1, math.ceil(exact - 0.05))   # a few minutes over a day isn't another day
    return {'crew_hours': round(float(crew_hours), 1), 'crew_count': max(1, int(crew_count or 1)),
            'low': low, 'high': max(low, math.ceil(exact * DURATION_SPREAD - 0.05))}


def project_estimate(counts, items_by_id, area_sqm, ps=None, lawn_sqm=0, new_lawn=True, scope=MAKEOVER, edging_m=0):
    """
    counts: {item_id(str): quantity}; items_by_id: {str(id): InventoryItem}.
    lawn_sqm: the design's open lawn (turf instead of soil & mulch); new_lawn False = keep the existing grass.
    scope: 'makeover' (the full garden: site prep, bed soil, turf) or 'existing' (planting into an existing
    garden: compost per planting hole, no ground work).
    edging_m: metres of bed edging the customer added (a lawn garden's upgrade; priced only while the office offers it).
    Returns lines, totals and the rates used (a snapshot for saving with a design).
    """
    ps = ps or PricingSettings.current()
    area = max(0.0, float(area_sqm or 0))
    prepared, beds, turf = ground_areas(area, lawn_sqm, new_lawn)
    work = work_quantities(counts, items_by_id, area, lawn_sqm, new_lawn, scope, edging_m)
    work['crew_hours'] = work_hours(work, ps)
    has_lawn = float(lawn_sqm or 0) > 0
    plants = labour = compost = Decimal(0)
    holes = 0
    plant_lines = []
    for key, qty in counts.items():
        pid, size = split_key(key)
        item = items_by_id.get(pid)
        if item is None or qty <= 0:
            continue
        size = size_of(item, size)
        unit = unit_price_for(item, size)
        plants += unit * qty
        labour += labour_rate(ps, layer_for(item, size)) * qty
        compost += compost_for(ps, item, scope) * qty
        gc = getattr(item, 'is_groundcover', False)
        holes += qty if item.category == 'plant' and not gc else 0
        plant_lines.append({'plant_id': str(item.id), 'name': line_name(item, size), 'quantity': qty, 'category': item.category,
                            'unit_price': _peso(unit), 'subtotal': _peso(unit * qty),
                            **({'size': SPECIMEN} if size else {}),
                            **({'unit': 'm²', 'groundcover': True} if gc else {})})
    d = lambda v: Decimal(str(round(v, 2)))  # noqa: E731
    lines = [
        {'key': 'plants', 'label': 'Plants & materials from our nursery', 'amount': _peso(plants)},
        {'key': 'labour', 'label': 'Planting & installation labour', 'amount': _peso(labour)},
    ]
    if scope == EXISTING:
        if holes:
            lines.append({'key': 'compost', 'label': f'Compost & soil for each planting hole ({holes} plants)',
                          'amount': _peso(compost)})
    else:
        lines += [
            {'key': 'site_prep', 'label': f'Site preparation ({prepared:g} m²)', 'amount': _peso(ps.site_prep_per_sqm * d(prepared))},
            {'key': 'materials', 'label': f"Soil, compost & mulch{' for the beds' if has_lawn else ''} ({round(beds, 1):g} m²)",
             'amount': _peso(ps.materials_per_sqm * d(beds))},
        ]
    if turf and scope != EXISTING:
        lines.append({'key': 'turf', 'label': f'New lawn: grass laid ({round(turf, 1):g} m²)',
                      'amount': _peso(ps.turf_per_sqm * d(turf))})
    edging = round(max(0.0, float(edging_m or 0)), 1)
    if edging and ps.edging_per_m > 0:
        lines.append({'key': 'edging', 'label': f'Bed edging round the beds ({edging:g} m)',
                      'amount': _peso(ps.edging_per_m * d(edging))})
    lines.append({'key': 'mobilization', 'label': 'Crew mobilisation & delivery', 'amount': _peso(ps.mobilization_fee)})
    subtotal = sum(Decimal(l['amount']) for l in lines)
    fee = subtotal * ps.design_fee_percent / 100
    lines.append({'key': 'design_fee', 'label': f'Design & project management ({float(ps.design_fee_percent):g}%)',
                  'amount': _peso(fee)})
    before_vat = subtotal + Decimal(_peso(fee))
    if before_vat < ps.minimum_project:
        lines.append({'key': 'minimum', 'label': 'Minimum project charge adjustment',
                      'amount': _peso(ps.minimum_project - before_vat)})
        before_vat = ps.minimum_project
    vat = before_vat * ps.vat_percent / 100 if ps.vat_registered else Decimal(0)
    if vat:
        lines.append({'key': 'vat', 'label': f'VAT ({float(ps.vat_percent):g}%)', 'amount': _peso(vat)})
    total = _peso(before_vat + vat)
    spread = float(ps.estimate_range_percent) / 100
    return {
        'lines': lines,
        'plant_breakdown': _ordered(plant_lines),
        'plant_cost': _peso(plants),
        'total': total,
        # Ranges rounded to ₱100: an estimate shouldn't look more precise than it is
        'low': int(round(total * (1 - spread), -2)),
        'high': int(round(total * (1 + spread), -2)),
        'is_sample_rates': ps.is_sample,
        'rates': rate_snapshot(ps),
        'scope': scope,
        'work': work,
        'duration': days_for(work['crew_hours'], crew_size_for(area), ps),
    }


def plants_only_estimate(counts, items_by_id, ps=None):
    """'I'll plant them myself': catalog prices + shop delivery, no labour or site work.
    Specimens are planted by our crew only, so here every plant is the standard size."""
    ps = ps or PricingSettings.current()
    plants = Decimal(0)
    plant_lines = []
    standard = {}
    for key, qty in counts.items():
        pid = split_key(key)[0]
        standard[pid] = standard.get(pid, 0) + qty
    for pid, qty in standard.items():
        item = items_by_id.get(str(pid))
        if item is None or qty <= 0:
            continue
        plants += item.unit_price * qty
        plant_lines.append({'plant_id': str(item.id), 'name': item.name, 'quantity': qty, 'category': item.category,
                            'unit_price': _peso(item.unit_price), 'subtotal': _peso(item.unit_price * qty),
                            **({'unit': 'm²', 'groundcover': True} if getattr(item, 'is_groundcover', False) else {})})
    has_features = any(l['category'] != 'plant' for l in plant_lines)
    lines = [{'key': 'plants', 'label': 'Plants & garden features from our nursery' if has_features
              else 'Plants from our nursery', 'amount': _peso(plants)},
             {'key': 'delivery', 'label': 'Delivery', 'amount': _peso(ps.shipping_fee)}]
    total = sum(l['amount'] for l in lines)
    # Catalog prices are exact, so there is no range to show
    return {'lines': lines, 'plant_breakdown': _ordered(plant_lines), 'plant_cost': _peso(plants), 'total': total,
            'low': total, 'high': total, 'is_sample_rates': ps.is_sample, 'rates': rate_snapshot(ps)}


# Budget bands — the same labels as the Project Hub's public price ranges (portfolio.PRICE_BANDS),
# so budgets and finished-project prices read the same everywhere.
BUDGET_BANDS = [
    {'label': 'Under ₱25K',     'min': 10_000,  'max': 25_000},
    {'label': '₱25K – ₱50K',    'min': 25_000,  'max': 50_000},
    {'label': '₱50K – ₱100K',   'min': 50_000,  'max': 100_000},
    {'label': '₱100K – ₱250K',  'min': 100_000, 'max': 250_000},
    {'label': '₱250K – ₱500K',  'min': 250_000, 'max': 500_000},
    {'label': '₱500K and up',   'min': 500_000, 'max': 1_000_000},
]
PLANTS_ONLY_BANDS = [
    {'label': 'Under ₱5K',      'min': 1_000,   'max': 5_000},
    {'label': '₱5K – ₱10K',     'min': 5_000,   'max': 10_000},
    {'label': '₱10K – ₱25K',    'min': 10_000,  'max': 25_000},
    {'label': '₱25K – ₱50K',    'min': 25_000,  'max': 50_000},
    {'label': '₱50K and up',    'min': 50_000,  'max': 100_000},
]


def _round_to(value, step, up):
    import math
    return int((math.ceil if up else math.floor)(value / step) * step)


def suggest_range(area_sqm, installed=True, ps=None, scope=MAKEOVER):
    """
    A realistic budget range for a garden of this size, from the rate card and catalog:
    a light planting (~0.25 plants/m², cheaper plants) to a full one (~0.6 plants/m²).
    """
    ps = ps or PricingSettings.current()
    plants = [i for i in InventoryItem.objects.filter(category='plant', is_groundcover=False, stock_quantity__gt=0, is_active=True) if i.unit_price > 0]
    if not plants:
        return None
    area = max(1.0, float(area_sqm))
    unit = sorted(float(installed_price(ps, i, scope) if installed else i.unit_price) for i in plants)
    cheap = unit[: max(1, len(unit) // 2)]
    light = area * 0.25 * cheap[len(cheap) // 2]
    full = area * 0.6 * (sum(unit) / len(unit))
    if installed:
        base = float(fixed_costs(ps, area, scope=scope))
        low = float(_apply_fee_vat(base + light, ps))
        high = float(_apply_fee_vat(base + full, ps))
        floor = float(ps.minimum_project) * (1 + float(ps.vat_percent) / 100 if ps.vat_registered else 1)
        low, high = max(low, floor), max(high, floor * 1.5)
    else:
        low, high = light + float(ps.shipping_fee), full + float(ps.shipping_fee)
    step = 1_000 if high < 20_000 else 5_000
    return {'low': max(step, _round_to(low, step, up=False)), 'high': _round_to(high, step, up=True)}


# Plants per m² for each fullness; light and full match suggest_range's ends
FULLNESS = {'light': 0.25, 'balanced': 0.4, 'full': 0.6}
# A layered planting: a few tall plants, more mid-height, mostly low plants and groundcover
LAYER_MIX = {'tall': 0.15, 'mid': 0.35, 'low': 0.5}
QUICK_MAX_AREA = 2500


def typical_planting(area_sqm, fullness='balanced'):
    """
    {item_id: quantity} for a typical garden of this size, from in-stock catalog plants:
    plants per m² by fullness, split across tall/mid/low, spread over the plants in each layer.
    A light planting uses the cheaper half of each layer. Returns (counts, items_by_id).
    """
    plants = [i for i in InventoryItem.objects.filter(category='plant', is_groundcover=False, stock_quantity__gt=0, is_active=True) if i.unit_price > 0]
    layers = {}
    for item in sorted(plants, key=lambda i: (i.unit_price, i.id)):
        layers.setdefault(layer_of(item), []).append(item)
    if fullness == 'light':
        layers = {k: v[: max(1, (len(v) + 1) // 2)] for k, v in layers.items()}
    present = {k: w for k, w in LAYER_MIX.items() if layers.get(k)}
    if not present:
        return {}, {}
    total = max(1, round(float(area_sqm) * FULLNESS[fullness]))
    weight = sum(present.values())
    counts = {}
    for layer, w in present.items():
        n = max(1, round(total * w / weight))
        group = layers[layer]
        for k in range(n):
            pid = str(group[k % len(group)].id)
            counts[pid] = counts.get(pid, 0) + 1
    return counts, {str(i.id): i for i in plants}


def _apply_fee_vat(amount, ps):
    total = Decimal(str(amount)) * (1 + ps.design_fee_percent / 100)
    return total * (1 + ps.vat_percent / 100) if ps.vat_registered else total


# ─────────────────────────────────────────────────────────────────────────────
# Views
# ─────────────────────────────────────────────────────────────────────────────


CAPACITY_CACHE_S = 600


def yard_capacity(width, length, installed=True, scope=MAKEOVER, new_lawn=True, ps=None):
    """
    What this yard can hold at healthy spacing, and what that costs: the layout engine plants each style as a lawn
    garden (garden_ai 3b) with no budget limit, its beds within LAWN_GARDEN_MAX_BEDS of the yard, and keeps the
    fullest. A budget above this can't
    be spent on plants — the designs stop when the beds are full. Returns
    {plants, plant_cost, total} (total: all-in when installed, plants + delivery when not), or None.
    """
    from django.core.cache import cache
    from . import layout_engine as engine
    ps = ps or PricingSettings.current()
    items = [i for i in InventoryItem.objects.filter(category='plant', is_groundcover=False, is_active=True, stock_quantity__gt=0) if i.unit_price > 0]
    if not items:
        return None
    import hashlib
    raw = '|'.join(map(str, (round(width, 1), round(length, 1), installed, scope, new_lawn, ps.updated_at,
                             sorted((i.id, str(i.unit_price), i.stock_quantity) for i in items))))
    key = 'capacity:' + hashlib.md5(raw.encode()).hexdigest()   # short and safe for any cache backend
    hit = cache.get(key)
    if hit is not None:
        return hit
    by_id = {str(i.id): i for i in items}
    specs = [s for s in engine.specs_from_inventory(items)]
    if installed:
        from dataclasses import replace
        specs = [replace(s, price=installed_price(ps, by_id[s.id], scope)) for s in specs]
    from . import plant_beds
    site = engine.Site(width, length)
    spacing = {s.id: s.spacing for s in specs}
    # The fullest of the three styles' lawn gardens (the most the yard takes in pesos, the lawn kept the main thing)
    best = None
    for style in engine.STYLES:
        tried = []
        for layout in engine.layouts_for(style, site):
            design = engine.generate(style, specs, site, 10_000_000, layout=f'{engine.LAWN_GARDEN}/{layout}')
            counts = {}
            for p in design['plants']:
                counts[p['plant_id']] = counts.get(p['plant_id'], 0) + 1
            cost = sum(float(by_id[pid].unit_price) * n for pid, n in counts.items())
            lawn_garden = design['garden_plan'].get('layout') == engine.LAWN_GARDEN
            beds = plant_beds.design_bed_area(design['plants'], by_id, width, length, spacing=spacing) if lawn_garden else None
            tried.append((beds, counts, cost))
        fits = ([t for t in tried if t[0] is None or t[0] <= engine.LAWN_GARDEN_MAX_BEDS * width * length]
                or [min(tried, key=lambda t: t[0])])
        beds, counts, cost = max(fits, key=lambda t: t[2])
        if best is None or cost > best[3]:
            best = (style, beds, counts, cost)
    style, beds, counts, plant_cost = best
    if installed:
        # (a lawn garden: the yard less its beds; a small courtyard planted freely has none)
        lawn = max(0.0, width * length - beds) if beds is not None else 0.0
        est = project_estimate(counts, by_id, width * length, ps, lawn, new_lawn, scope)
        total = est['total']
    else:
        total = plant_cost + float(ps.shipping_fee)
    out = {'plants': sum(counts.values()), 'plant_cost': _peso(plant_cost), 'total': _peso(total)}
    cache.set(key, out, CAPACITY_CACHE_S)
    return out


@api_view(['GET'])
@permission_classes([AllowAny])
def budget_suggestion(request):
    """
    GET /api/pricing/suggest/?area_sqm=120&mode=install|plants[&width=&length=&scope=makeover|existing&lawn=new|keep]
    → bands + a suggested range for the yard. With width and length, also `capacity`: what the beds can hold
    (yard_capacity), and the suggested range never goes above it.
    """
    params = request.query_params
    installed = params.get('mode', 'install') != 'plants'
    scope = params.get('scope', MAKEOVER) if params.get('scope') in SCOPES else MAKEOVER
    new_lawn = params.get('lawn', 'new') != 'keep' and scope != EXISTING
    try:
        area = float(params.get('area_sqm', 100))
        if not 0 < area <= 40000:
            raise ValueError
        width = float(params['width']) if params.get('width') else None
        length = float(params['length']) if params.get('length') else None
        if width is not None and not (0 < width <= 200 and 0 < (length or 0) <= 200):
            raise ValueError
    except (TypeError, ValueError):
        return Response({'error': 'area_sqm must be a number between 0 and 40000 (width and length up to 200 m).'},
                        status=status.HTTP_400_BAD_REQUEST)
    suggested = suggest_range(area, installed, scope=scope)
    capacity = yard_capacity(width, length, installed, scope, new_lawn) if width and length else None
    if suggested and capacity:
        # Never suggest more than the beds can hold
        step = 1_000 if capacity['total'] < 20_000 else 5_000
        top = _round_to(capacity['total'], step, up=True)
        suggested = {'low': min(suggested['low'], top), 'high': min(suggested['high'], top)}
    return Response({'bands': BUDGET_BANDS if installed else PLANTS_ONLY_BANDS, 'suggested': suggested,
                     'capacity': capacity})

class EstimateThrottle(AnonRateThrottle):
    scope = 'estimates'


@api_view(['GET', 'PATCH'])
@permission_classes([AllowAny])
def pricing_settings(request):
    ps = PricingSettings.current()
    if request.method == 'GET':
        return Response(rate_snapshot(ps))

    from .views_api import IsOfficeAdmin
    if not IsOfficeAdmin().has_permission(request, None):
        return Response({'detail': 'Office admins only.'}, status=status.HTTP_403_FORBIDDEN)
    errors = {}
    for field in RATE_FIELDS:
        if field not in request.data:
            continue
        if field in WORK_LIMITS:   # crew-hours: a 0-hour day would make every job endless
            low, high = WORK_LIMITS[field]
            try:
                value = Decimal(str(request.data[field]))
                if not low <= value <= high:
                    raise ValueError
                setattr(ps, field, value.quantize(Decimal('0.01')))
            except (ValueError, ArithmeticError):
                errors[field] = f'Enter a number of hours from {low:g} to {high:g}.'
            continue
        try:
            value = Decimal(str(request.data[field]))
            if value < 0 or (field in PERCENT_FIELDS and value > 100) or value > Decimal('100000000'):
                raise ValueError
            setattr(ps, field, value.quantize(Decimal('0.01')))
        except (ValueError, ArithmeticError):
            errors[field] = 'Enter a number from 0' + (' to 100.' if field in PERCENT_FIELDS else ' up.')
    if 'vat_registered' in request.data:
        ps.vat_registered = str(request.data['vat_registered']).lower() in ('1', 'true', 'yes', 'on')
    if 'service_area' in request.data:
        ps.service_area = str(request.data['service_area'])[:200]
    if errors:
        return Response(errors, status=status.HTTP_400_BAD_REQUEST)
    before = rate_snapshot(PricingSettings.current())
    ps.is_sample = False
    ps.updated_by = request.user
    ps.save()
    after = rate_snapshot(ps)
    changed = [k for k in (*RATE_FIELDS, 'vat_registered', 'service_area') if str(before.get(k)) != str(after.get(k))]
    if changed:
        from . import activity
        shown = ', '.join(f'{k.replace("_", " ")} {before.get(k)} → {after.get(k)}' for k in changed[:4])
        activity.record(request.user, 'settings', 'pricing_changed',
                        'Changed the rate card: ' + shown + (f' and {len(changed) - 4} more' if len(changed) > 4 else ''),
                        link='/pricing-settings', fields=changed)
    return Response(after)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([EstimateThrottle])
def pricing_estimate(request):
    """Installed-price estimate for a list of catalog items on a garden of area_sqm."""
    raw = request.data.get('items')
    if not isinstance(raw, list) or len(raw) > 500:
        return Response({'error': 'items must be a list of {product_id, quantity, size?}.'}, status=status.HTTP_400_BAD_REQUEST)
    counts = {}
    for entry in raw:
        try:
            pid, qty = str(int(entry['product_id'])), int(entry.get('quantity', 1))
        except (KeyError, TypeError, ValueError):
            return Response({'error': 'Each item needs a numeric product_id and quantity.'}, status=status.HTTP_400_BAD_REQUEST)
        if not 1 <= qty <= 999:
            return Response({'error': 'Quantities must be between 1 and 999.'}, status=status.HTTP_400_BAD_REQUEST)
        key = line_key(pid, entry.get('size') if isinstance(entry, dict) else '')   # specimen size: its own line
        counts[key] = counts.get(key, 0) + qty
    try:
        area = float(request.data.get('area_sqm', 0))
        if not 0 <= area <= 40000:
            raise ValueError
    except (TypeError, ValueError):
        return Response({'error': 'area_sqm must be a number between 0 and 40000.'}, status=status.HTTP_400_BAD_REQUEST)
    # A design with an open lawn (AI Designer): turf on the lawn, soil & mulch on the beds
    try:
        lawn = float(request.data.get('lawn_sqm') or 0)
        if not 0 <= lawn <= area:
            raise ValueError
    except (TypeError, ValueError):
        return Response({'error': 'lawn_sqm must be a number between 0 and area_sqm.'}, status=status.HTTP_400_BAD_REQUEST)
    new_lawn = str(request.data.get('new_lawn', 'true')).strip().lower() not in ('false', '0', 'no')
    # Bed edging the customer added to a lawn garden (metres round its beds)
    try:
        edging = float(request.data.get('edging_m') or 0)
        if not 0 <= edging <= 5000:
            raise ValueError
    except (TypeError, ValueError):
        return Response({'error': 'edging_m must be a number of metres between 0 and 5000.'}, status=status.HTTP_400_BAD_REQUEST)
    # Priced the way the AI Designer priced the design, so an edited design keeps the same terms:
    # install false = plants only (catalog + delivery); scope = makeover | existing garden
    installed = str(request.data.get('install', 'true')).strip().lower() not in ('false', '0', 'no')
    scope = request.data.get('scope') or MAKEOVER
    if scope not in SCOPES:
        return Response({'error': f"scope must be one of {', '.join(SCOPES)}."}, status=status.HTTP_400_BAD_REQUEST)
    items = {str(i.id): i for i in InventoryItem.objects.filter(id__in={split_key(k)[0] for k in counts})}
    if not installed:
        return Response(plants_only_estimate(counts, items))
    return Response(project_estimate(counts, items, area, lawn_sqm=lawn, new_lawn=new_lawn, scope=scope, edging_m=edging))


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([EstimateThrottle])
def quick_estimate(request):
    """GET /api/pricing/quick/?area_sqm=80&fullness=light|balanced|full&mode=install|plants → landing-page estimate."""
    fullness = request.query_params.get('fullness', 'balanced')
    installed = request.query_params.get('mode', 'install') != 'plants'
    if fullness not in FULLNESS:
        return Response({'error': 'fullness must be light, balanced or full.'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        area = float(request.query_params.get('area_sqm', 0))
        if not 1 <= area <= QUICK_MAX_AREA:
            raise ValueError
    except (TypeError, ValueError):
        return Response({'error': f'area_sqm must be a number between 1 and {QUICK_MAX_AREA}.'}, status=status.HTTP_400_BAD_REQUEST)
    counts, items = typical_planting(area, fullness)
    if not counts:
        return Response({'error': 'No plants in stock to estimate with.'}, status=status.HTTP_404_NOT_FOUND)
    est = project_estimate(counts, items, area) if installed else plants_only_estimate(counts, items)
    est.update(area_sqm=area, fullness=fullness, mode='install' if installed else 'plants',
               plant_count=sum(counts.values()))
    return Response(est)
