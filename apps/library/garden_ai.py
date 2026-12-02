"""
AI Garden Designer — hybrid pipeline: Gemini for creativity, the smart layout engine
for correctness and availability.

  POST /api/scan-zones/        photo → suggested keep-clear zones (customer confirms them)
  POST /api/generate-layouts/  budget, lot size, plants, keep_clear_zones → 3 designs
  GET  /api/ai-designer/health/   office admin: how often AI vs smart layouts were used

Per request:
  • Symmetrical and Minimalist always come from the layout engine (instant, free).
  • Lush / Organic is the AI "signature" design (1 Gemini call) when available; the
    engine checks and repairs it (spacing, keep-clear zones, stock, budget).
  • If Gemini is off, out of quota, failing, or the customer used their daily AI
    designs, the engine designs Lush / Organic too. The customer always gets 3 designs.

Settings: AI_MODE = 'auto' | 'engine_only' (env; 'engine_only' skips Gemini, e.g. on demo day).
"""
import hashlib
import json
import logging
import math
import os
import random
import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import List
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db.models import Avg, Count
from django.utils import timezone
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from . import layout_engine as engine
from . import plant_beds
from .models import InventoryItem, LayoutGenerationLog, PricingSettings
from .pricing import (
    EXISTING, MAKEOVER, SCOPES, SPECIMEN, fixed_costs, installed_price, is_small_stone, labour_rate, layer_for, layer_of,
    line_key, offers_specimen, plant_budget_from_all_in, plants_only_estimate, project_estimate,
)
from .utils import scan_image_objects, scan_image_zones
from . import groundcover as gcover, site_survey, sun_map

logger = logging.getLogger(__name__)

GRID_COLS = GRID_ROWS = engine.GRID
GEMINI_TIMEOUT_MS = 20_000
AI_STYLE = 'Lush / Organic'          # the one design Gemini makes

# The bed layout a lawn garden is placed as may plant at most this share less than the biggest one (3b)
LAYOUT_SPEND_SLACK = 0.03
# What the customer is told about the garden's layout (layout_engine.LAWN_GARDEN: every design since 2026-12-01)
_LAYOUT_NOTES = {
    engine.LAWN_GARDEN: 'A lawn garden: grass covers the yard and each plant or group sits in its own mulched bed, cut '
                        'for it as it establishes. Widen the bed edge as the plants grow, so the mower never meets a stem.',
}
_CACHE_TTL = 300                     # identical requests within 5 min reuse the result
_BREAKER_KEY = 'gemini_breaker'


# ─────────────────────────────────────────────────────────────────────────────
# Gemini response schema
# ─────────────────────────────────────────────────────────────────────────────

class PlantArrangement(BaseModel):
    plant_id: str
    gx: int = Field(..., ge=0)   # grid column 0..GRID_COLS-1
    gz: int = Field(..., ge=0)   # grid row    0..GRID_ROWS-1 (0 = back, 19 = front)
    rotation: float


class PlantCostBreakdown(BaseModel):
    plant_id: str
    name: str
    quantity: int
    unit_price: int
    subtotal: int


class GardenDesignSchema(BaseModel):
    design_name: str
    reasoning: str
    total_cost: int
    plants: List[PlantArrangement]
    plant_breakdown: List[PlantCostBreakdown]


def expand_grid_coords(plants, lot_width, lot_length):
    """AI grid indices → metres (cell centres)."""
    cell_w, cell_l = lot_width / GRID_COLS, lot_length / GRID_ROWS
    out = []
    for p in plants:
        item = dict(p)
        item['x'] = round((item.pop('gx', 0) + 0.5) * cell_w, 3)
        item['z'] = round((item.pop('gz', 0) + 0.5) * cell_l, 3)
        out.append(item)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Availability: AI mode, circuit breaker, quotas
# ─────────────────────────────────────────────────────────────────────────────

def ai_mode():
    return os.environ.get('AI_MODE', 'auto').strip().lower()


def gemini_api_key():
    key = os.environ.get('GOOGLE_API_KEY') or os.environ.get('GEMINI_API_KEY')
    return None if not key or key == 'your_gemini_api_key_here' else key


def breaker_open():
    """True while Gemini is paused after a failure (no point waiting on it)."""
    return cache.get(_BREAKER_KEY) is not None


def trip_breaker(error_text):
    """
    Daily quota exhausted → pause until the quota resets (midnight Pacific time).
    Anything else (outage, timeout) → pause for 5 minutes.
    """
    text = str(error_text)
    if 'RESOURCE_EXHAUSTED' in text and ('PerDay' in text or 'per day' in text.lower()):
        now = datetime.now(ZoneInfo('America/Los_Angeles'))
        reset = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
        seconds, reason = int((reset - now).total_seconds()), 'quota'
    else:
        seconds, reason = 300, 'unavailable'
    cache.set(_BREAKER_KEY, reason, timeout=seconds)
    logger.warning("Gemini paused for %s s (%s): %s", seconds, reason, text[:160])
    return reason


class StaffExemptThrottle(UserRateThrottle):
    """Per-customer daily limit; staff are exempt (so demos can't get locked out)."""

    def allow_request(self, request, view):
        if request.user.is_staff or request.user.is_superuser:
            return True
        return super().allow_request(request, view)


class AILayoutThrottle(StaffExemptThrottle):
    """Daily AI (Gemini) designs per customer — settings 'ai_layouts'."""
    scope = 'ai_layouts'


class SmartLayoutThrottle(StaffExemptThrottle):
    """Generous anti-abuse limit for engine generations — settings 'smart_layouts'."""
    scope = 'smart_layouts'


class ZoneScanThrottle(StaffExemptThrottle):
    """Photo zone scans (Gemini Vision) — settings 'zone_scans'."""
    scope = 'zone_scans'


# ─────────────────────────────────────────────────────────────────────────────
# Gemini call
# ─────────────────────────────────────────────────────────────────────────────

def _system_instruction(specs, keep_clear_cells, has_features=False, lawn_cells=()):
    instruction = (
        "You are an expert tropical landscape architect. Design a garden people can live in: planting beds "
        "around the edges and an open lawn in the middle. Use the user's budget well — treat it as a TARGET, "
        "not a ceiling; aim for at least 75% of it without going over — but fill the BEDS, never the lawn.\n\n"
        "Generate ONE lush, organic garden layout: layered planting, drifts of the same plant, a tall back "
        "screen and a dense low border, all in the beds around the open lawn (its cells are listed below).\n"
        f"Use integer grid indices: gx 0..{GRID_COLS - 1} (left → right), gz 0..{GRID_ROWS - 1} where "
        "gz 0 is the BACK of the garden (furthest from the viewer) and gz 19 the FRONT. Tall plants (2.5 m+ "
        f"fully grown) go in the back half only (gz 0..{GRID_ROWS // 2 - 1}); low plants towards the front.\n"
        "COMPATIBILITY: keep low-water and high-water plants in separate beds, keep aggressive spreaders "
        "(AGGRESSIVE ROOTS, e.g. bamboo) at the back with a buffer around them, and keep low full-sun plants "
        "out from under tall plants. Shade-loving plants go beside or under taller plants.\n"
        "LOOKS: keep the flowers to one colour family, hot (red, orange, yellow) or cool (pink, purple); white "
        "and foliage plants go with either. Set contrasting shapes and leaf colours side by side (a palm beside a "
        "mounding shrub, variegated leaves against plain green), repeat the same few plants in groups, and use each "
        "plant for its listed role (specimen at the focal point, structure in screens and frames, edging along the "
        "front border).\n"
        "SPACING: keep plants at least their listed spacing apart (centre to centre) and never stack two "
        "plants in one cell. STOCK: never use more of a plant than its stock.\n"
        "Rotation must be between 0 and 360 degrees.\n\n"
    )
    if keep_clear_cells:
        cells = ', '.join(f'({gx},{gz})' for gx, gz in sorted(keep_clear_cells))
        instruction += (f"KEEP-CLEAR CELLS — existing paths, pools or structures"
                        + (", plus the customer's garden features (seating and its walkway, rocks, pots, lights, "
                           "water features; already placed)"
                           if has_features else '')
                        + f", DO NOT PLANT HERE: {cells}\n\n")
    if lawn_cells:
        cells = ', '.join(f'({gx},{gz})' for gx, gz in sorted(lawn_cells))
        instruction += f"OPEN LAWN CELLS — the lawn and the way in from the house, DO NOT PLANT HERE: {cells}\n\n"
    instruction += (
        "REASONING (MANDATORY): 1-2 sentences on plant choice, layout, spacing and budget.\n"
        "COST BREAKDOWN (MANDATORY): plant_id, name, quantity, unit_price, subtotal; subtotals sum to total_cost.\n"
        "PLANT ID (MANDATORY): only exact IDs from the catalog. Invented IDs are discarded."
    )
    return instruction


def _looks(spec):
    """', flowers red, leaves green, palm, role specimen' — only what the office has set (InventoryItem looks)."""
    parts = [f"flowers {spec.flower}" if spec.flower else '',
             f"leaves {spec.foliage.replace('_', ' ')}" if spec.foliage else '',
             spec.form, f"role {spec.role}" if spec.role else '']
    return ''.join(f', {p}' for p in parts if p)


def _user_prompt(specs, catalog_items, plant_budget, lot_w, lot_l, preferred_ids, site_features, installed=True,
                 compat_note=''):
    desc = {str(i.id): i.description for i in catalog_items}
    catalog = '\n'.join(
        f"- ID '{s.id}': {s.name} — ₱{s.price}{' installed' if installed else ''}, height {s.height:g} m now, {s.grown:g} m fully grown ({s.layer}), "
        f"sun: {s.sunlight}, water: {s.water_need}{', AGGRESSIVE ROOTS' if s.is_invasive else ''}, "
        f"spacing {s.spacing:g} m, stock {s.stock}" + _looks(s) + (f" ({desc[s.id]})" if desc.get(s.id) else '')
        for s in specs
    )
    floor = int(plant_budget * engine.BUDGET_FLOOR)
    cell_w, cell_l = lot_w / GRID_COLS, lot_l / GRID_ROWS
    return (
        f"Plant catalog:\n{catalog}\n\n"
        + (f"Planting budget (installed prices, i.e. plant + planting labour): " if installed else "Plant budget: ")
        + f"spend between ₱{floor} and ₱{plant_budget}.\n"
        f"Lot: {lot_w:g} m wide × {lot_l:g} m deep; one grid cell is {cell_w:.2f} m × {cell_l:.2f} m.\n"
        + ("The customer chose every plant in this catalog: use ONLY these plant IDs, no others.\n"
           if preferred_ids else "Choose freely from the catalog.\n")
        + (f"Site features from the customer's photo: {site_features}.\n" if site_features else '')
        + compat_note
        + f"Generate exactly ONE '{AI_STYLE}' design. Set design_name to '{AI_STYLE}'."
    )


def call_gemini(api_key, system_instruction, prompt):
    """One Gemini design. Raises on failure (callers trip the breaker). One retry on a 503."""
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
    last = None
    for attempt in range(2):
        try:
            response = client.models.generate_content(
                model='gemini-2.5-flash', contents=prompt,
                config={'system_instruction': system_instruction, 'response_mime_type': 'application/json',
                        'response_schema': GardenDesignSchema, 'temperature': 0.5},
            )
            if getattr(response, 'parsed', None) is not None:
                return response.parsed.model_dump()
            return json.loads(response.text)
        except Exception as e:  # noqa: BLE001 — any failure means "use the engine"
            last = e
            if attempt == 0 and ('503' in str(e) or 'UNAVAILABLE' in str(e)):
                time.sleep(1.5)
                continue
            break
    raise last


# ─────────────────────────────────────────────────────────────────────────────
# Pricing & response shape
# ─────────────────────────────────────────────────────────────────────────────

def _price(design, items_by_id, area_sqm, ps, installed=True, lawn_sqm=0.0, new_lawn=True, scope=MAKEOVER):
    """Price a design from the rate card (the AI's own totals are never trusted)."""
    counts = {}
    for p in design['plants']:
        if not p.get('is_existing'):
            key = line_key(p['plant_id'], p.get('size') or '')   # a specimen-size plant is its own line (pricing.py)
            counts[key] = counts.get(key, 0) + 1
    for g in design.get('groundcover') or []:   # groundcover: m² covered (priced per m²)
        counts[g['plant_id']] = counts.get(g['plant_id'], 0) + int(g['area_sqm'])
    est = (project_estimate(counts, items_by_id, area_sqm, ps, lawn_sqm, new_lawn, scope) if installed
           else plants_only_estimate(counts, items_by_id, ps))
    design['plant_cost'] = est['plant_cost']
    design['total_cost'] = est['total']
    design['cost_breakdown'] = {'lines': est['lines'], 'total': est['total'], 'low': est['low'],
                                'high': est['high'], 'is_sample_rates': est['is_sample_rates']}
    design['plant_breakdown'] = est['plant_breakdown']
    design['cost_estimate'] = est  # saved with the design when booked (includes the rates used)
    return design


SPECIMEN_FROM = 0.10   # a design leaving more than this share of its plant budget unspent gets specimen sizes


def _specimen_upgrade(design, plant_budget, specs_by_id, items_by_id, prices, ps, scope):
    """A budget bigger than the beds can hold (they're full at healthy spacing): plant the trees and shrubs that
    shape the garden as SPECIMENS — bigger, older nursery stock (InventoryItem.specimen_price / specimen_height), so the
    garden looks established on day one. Focal specimens first, then structure plants, then the tallest; every plant
    of a species together (mirrored pairs and drifts stay matched); a species only when all of it fits in what's left;
    the low border stays standard (it fills in within months). Installed jobs only (our crew plants specimens).
    Marks the plants {'size': 'specimen'} and returns the customer's note, or None."""
    plants = [p for p in design['plants'] if not p.get('is_existing')]
    spent = sum(prices.get(str(p['plant_id']), 0) for p in plants)
    left = plant_budget - spent
    if plant_budget <= 0 or left <= SPECIMEN_FROM * plant_budget:
        return None
    groups = {}
    for p in plants:
        pid = str(p['plant_id'])
        spec, item = specs_by_id.get(pid), items_by_id.get(pid)
        if spec is None or not spec.is_plant or spec.layer == 'low' or item is None or not offers_specimen(item):
            continue
        groups.setdefault(pid, []).append(p)

    def extra(item):   # one plant's installed cost, specimen less standard (nursery price and its labour class)
        return int(item.specimen_price - item.unit_price
                   + labour_rate(ps, layer_for(item, SPECIMEN)) - labour_rate(ps, layer_of(item)))

    rank = {'specimen': 0, 'structure': 1}
    upgraded = []
    for pid in sorted(groups, key=lambda k: (rank.get(specs_by_id[k].role, 2), -specs_by_id[k].grown, k)):
        item = items_by_id[pid]
        cost = extra(item) * len(groups[pid])
        if 0 < cost <= left:
            for p in groups[pid]:
                p['size'] = SPECIMEN
            left -= cost
            upgraded.append((item, len(groups[pid])))
    if not upgraded:
        return None
    if plant_budget - left >= engine.BUDGET_FLOOR * plant_budget:
        design['budget_note'] = None   # the budget is used now
    names = [f"the {item.name} ({float(item.specimen_height):g} m at planting)" for item, _ in upgraded]
    listed = ', '.join(names[:-1]) + (' and ' if len(names) > 1 else '') + names[-1]
    return (f"Your budget is more than these beds hold at healthy spacing, so we plant {listed} at specimen size: "
            "bigger, more mature plants that make the garden look established from day one.")


# A design that leaves at least this share of the budget (and UPGRADE_MIN pesos) unspent is "fully planted": the
# lawn garden holds what it holds, so the customer is told so and offered what a landscaper would add next
UPGRADE_FROM = 0.10
UPGRADE_MIN = 1000
# How the engine's "planted full before the budget ran out" notes begin (layout_engine budget notes): a lawn garden's
# and a design with its own lawn shape's. With the customer's own picks these are explained in their terms instead.
FULL_NOTES = ('Your lawn garden is fully planted', 'The planting beds are full')
FEATURE_MIN = 200   # ₱: a garden feature worth suggesting on its own (cheaper ones are stones sold by the piece)


def _upgrades(design, ps, installed, scope, items_by_id, feature_pool):
    """What the money a fully planted design leaves could add, for the customer to choose (never added for them):
    bed edging round a lawn garden's beds (only while the office prices it), bigger plants where the catalog sells
    specimens (installed jobs), and garden features in stock that the design doesn't have yet.
    feature_pool: [(InventoryItem, installed or catalog price)] → [{kind, …}]"""
    out = []
    plan = design.get('garden_plan') or {}
    edge = float(plan.get('edge_m') or 0)
    if installed and ps.edging_per_m > 0 and plan.get('layout') == engine.LAWN_GARDEN and edge >= 1:
        out.append({'kind': 'edging', 'metres': round(edge, 1), 'per_m': float(ps.edging_per_m),
                    'cost': int(round(_all_in(float(ps.edging_per_m) * edge, ps)))})
    if installed:
        bigger = sum(1 for p in design['plants'] if not p.get('is_existing') and p.get('size') != SPECIMEN
                     and str(p.get('plant_id')) in items_by_id and offers_specimen(items_by_id[str(p['plant_id'])])
                     and layer_of(items_by_id[str(p['plant_id'])]) != 'low')
        if bigger:
            out.append({'kind': 'specimen', 'count': bigger})
    # Features that fit the money left, the ones that change the garden first: a seat, then the larger rocks. Small
    # stones sold by the piece (under FEATURE_MIN) are a finishing material, named only when nothing else fits.
    used = {str(p.get('plant_id')) for p in design['plants']}
    cost = (lambda price: _all_in(price, ps)) if installed else float
    left = float(design.get('room_left') or 0)
    extra = [(i, price) for i, price in feature_pool if str(i.id) not in used and cost(price) <= left]
    extra = [t for t in extra if t[1] >= FEATURE_MIN] or extra
    if extra:
        extra.sort(key=lambda t: (t[0].category != 'furniture', -t[1], t[0].name))
        shown = extra[:3]
        out.append({'kind': 'features', 'names': [i.name for i, _ in shown], 'more': max(0, len(extra) - 3),
                    'from': int(round(min(cost(price) for _, price in shown)))})
    return out


def _all_in(amount, ps):
    """Pre-fee, pre-VAT amount → what the customer pays."""
    total = amount * (1 + float(ps.design_fee_percent) / 100)
    return total * (1 + float(ps.vat_percent) / 100) if ps.vat_registered else total


def _existing_markers(zones, lot_w, lot_l):
    """Hidden obstacle markers for detected features (the 3D canvas keeps plants off them)."""
    markers = []
    for z in zones:
        zone = engine.ZONES.get(z.get('zone'))
        if not zone:
            continue
        gx = (zone['gx'][0] + zone['gx'][1] + 1) / 2
        gz = (zone['gz'][0] + zone['gz'][1] + 1) / 2
        markers.append({'plant_id': z.get('label') or z['zone'], 'zone': z['zone'], 'label': z.get('label', ''),
                        'x': round(gx * lot_w / GRID_COLS, 3), 'z': round(gz * lot_l / GRID_ROWS, 3),
                        'rotation': 0.0, 'is_existing': True})
    return markers


_NOTICES = {
    'quota':       "Our AI designer has reached today's limit, so all three are Smart layouts from our design engine.",
    'unavailable': "Our AI designer is temporarily unavailable, so all three are Smart layouts from our design engine.",
    'error':       "Our AI designer didn't respond in time, so all three are Smart layouts from our design engine.",
    'user_quota':  "You've used today's AI designs, so these are Smart layouts. AI designs refresh tomorrow.",
    'disabled':    None,
}


def _cache_key(*parts):
    return 'layouts:' + hashlib.md5(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


FEATURE_CATEGORIES = ('furniture', 'hardscape')
MAX_SEATS, MAX_FEATURE_KINDS = 2, 6
MAX_FEATURE_QTY = 300   # sanity bound when reading the request; the real limits come from the yard (rock_limits)


def rock_limits(area_sqm):
    """Most of one kind of rock for a yard of this area (m²), mirrored in the AI form (data/pricing.js
    rockLimits): an accent boulder per ~12 m² (3–30), a small garden stone per m² (24–300). More than that
    crowds the beds and the design can't place them well."""
    a = max(0.0, float(area_sqm or 0))
    return max(3, min(30, round(a / 12))), max(24, min(300, round(a)))


def feature_limits(area_sqm):
    """Most pots, garden lights and water features (each kind) for a yard of this area (m²), mirrored in the AI form
    (data/pricing.js featureLimits): a pot per ~10 m² (2–12: a pair at the way in, more round the lawn), a light per
    ~6 m² (4–30: the walkways and the lawn's edge), one water feature (a second, balancing it, from 150 m²)."""
    a = max(0.0, float(area_sqm or 0))
    return {'pot': max(2, min(12, round(a / 10))), 'light': max(4, min(30, round(a / 6))),
            'water': 2 if a >= 150 else 1}


FEATURE_LIMIT_NAMES = {'pot': 'pots', 'light': 'garden lights', 'water': 'water features'}


def _parse_features(value):
    """[{id, quantity}] → {id: quantity}. Raises ValueError with a customer-readable message."""
    out = {}
    for entry in _parse_list(value, 'features'):
        try:
            fid, qty = str(int(entry['id'])), int(entry.get('quantity', 1))
        except (KeyError, TypeError, ValueError):
            raise ValueError('Each garden feature needs a numeric id and quantity.')
        if not 1 <= qty <= MAX_FEATURE_QTY:   # per-kind limits (seats, by yard size) are checked once the items are known
            raise ValueError(f'Garden feature quantities must be between 1 and {MAX_FEATURE_QTY}.')
        out[fid] = qty
    if len(out) > MAX_FEATURE_KINDS:
        raise ValueError(f'Choose at most {MAX_FEATURE_KINDS} kinds of garden features.')
    return out


def _parse_plant_qty(value, preferred):
    """[{id, quantity}] → {id: quantity} for plants the customer picked and gave an amount ("let us decide" =
    no entry). Raises ValueError with a customer-readable message."""
    out = {}
    for entry in _parse_list(value, 'plant_qty'):
        try:
            pid, qty = str(int(entry['id'])), int(entry.get('quantity'))
        except (KeyError, TypeError, ValueError):
            raise ValueError('Each plant amount needs a numeric id and quantity.')
        if not 1 <= qty <= engine.MAX_PLANT_QTY:
            raise ValueError(f'Plant amounts must be between 1 and {engine.MAX_PLANT_QTY}.')
        if pid not in set(preferred):
            raise ValueError('Set an amount only for plants you picked.')
        out[pid] = qty
    return out


def _feature_cells(specs, site, plant_budget, seed, features, plan=None):
    """Grid cells the features of the AI design will take (seat pads, walkway, rocks) — for the prompt.
    plan: the AI design's plan (the bed layout chosen for the budget); default the style's normal one."""
    if not features:
        return set()
    layout = engine.Layout(site, list(specs) + [f for f, _ in features], plan or engine.garden_plan(AI_STYLE, site, specs, seed))
    engine.place_features(layout, features, plant_budget, AI_STYLE, seed)
    cells = set()
    for p in layout.plants:
        r = layout.specs[p['plant_id']].spacing / 2
        gx0, gz0 = site.cell_of(max(0, p['x'] - r), max(0, p['z'] - r))
        gx1, gz1 = site.cell_of(min(site.width - 1e-6, p['x'] + r), min(site.length - 1e-6, p['z'] + r))
        cells.update((gx, gz) for gx in range(gx0, gx1 + 1) for gz in range(gz0, gz1 + 1))
    if layout.path:
        x0, x1, z0, z1 = layout.path
        z = z0
        while z < z1:
            for x in (x0, (x0 + x1) / 2, x1):
                cells.add(site.cell_of(min(site.width - 1e-6, max(0, x)), min(site.length - 1e-6, z)))
            z += site.cell_l / 2
    return cells


SUN_LEVELS = ('full', 'part', 'shade')            # 6 h+ of direct sun / 3–6 h / under 3 h
MAINTENANCE_LEVELS = ('low', 'medium', 'high')
_SUN_WORDS = {'full': 'full sun (6+ hours)', 'part': 'part sun (3–6 hours)', 'shade': 'mostly shade (under 3 hours)'}


def _sun_unsuited(spec, sun):
    return 'needs full sun' if sun == 'shade' and spec.sunlight == 'full_sun' else None


def _care_unsuited(spec, maintenance):
    if maintenance == 'low' and spec.water_need == 'high':
        return 'needs frequent watering'
    if maintenance == 'low' and spec.is_invasive:
        return 'spreads and needs root control'
    return None


def _unsuited(spec, sun, maintenance):
    """Why a plant doesn't suit this yard (None when it does)."""
    return _sun_unsuited(spec, sun) or _care_unsuited(spec, maintenance)


def _conditions_note(sun, maintenance, cap):
    """The yard's conditions for the AI prompt ('' when nothing was said)."""
    parts = []
    if sun:
        parts.append(f"The yard gets {_SUN_WORDS[sun]} of direct sun a day: choose plants that thrive in it.")
    if maintenance == 'low':
        parts.append(f"The owner wants a LOW-MAINTENANCE garden: fewer, larger plants and generous mulch; "
                     f"use at most {cap} plants.")
    elif maintenance == 'high':
        parts.append("The owner enjoys gardening: richer, more varied planting is welcome.")
    return ('\n' + ' '.join(parts) + '\n') if parts else ''


def suit_conditions(specs, sun, maintenance, chosen):
    """
    Match the plants to the yard. The customer's own picks are binding: kept, with a note.
    Free choice: sun first — the wrong light kills a plant — then the care level, which is a preference:
    when both together leave no plants, the care level gives way (with a note), never the sun; only when
    no plant in stock suits the light does the design fall back to the wider catalogue.
    Returns (specs, notes).
    """
    plants = [s for s in specs if s.is_plant]
    bad = [s for s in plants if _unsuited(s, sun, maintenance)]
    if not bad:
        return specs, []
    if chosen:
        names = '; '.join(f'{s.name} {_unsuited(s, sun, maintenance)}' for s in bad[:4]) + ('…' if len(bad) > 4 else '')
        return specs, [f"Heads-up on your picks: {names}. We kept them as you chose; ask us about alternatives."]
    lit = [s for s in specs if not (s.is_plant and _sun_unsuited(s, sun))]
    if not any(s.is_plant for s in lit):
        return specs, ["We don't have plants in stock for that much shade right now, so this design uses our wider "
                       "catalogue. Our team can suggest shade-tolerant swaps at the site visit."]
    easy = [s for s in lit if not (s.is_plant and _care_unsuited(s, maintenance))]
    if not any(s.is_plant for s in easy):
        return lit, ["The plants we have for your light need a little more care than you asked for (regular "
                     "watering). Our team can suggest easier-care swaps at the site visit."]
    return easy, []


def _lawn_cells(plan, site):
    """Grid cells whose centre is on the plan's open lawn or entry — for the prompt (repair enforces the exact shape)."""
    if not plan.lawn:
        return set()
    return {(gx, gz) for gx in range(GRID_COLS) for gz in range(GRID_ROWS)
            if plan.depth_inside((gx + 0.5) * site.cell_w, (gz + 0.5) * site.cell_l) > 0}


def _parse_list(value, name):
    if value in (None, ''):
        return []
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        raise ValueError(f'{name} must be a list or a JSON array string.')
    if not isinstance(parsed, list):
        raise ValueError(f'{name} must be a list or a JSON array string.')
    return parsed


# ─────────────────────────────────────────────────────────────────────────────
# Views
# ─────────────────────────────────────────────────────────────────────────────

class GenerateLayoutsView(APIView):
    """
    POST /api/generate-layouts/
      budget (int, required), lot_width / lot_length (m, required),
      preferred_plant_ids (list: when given, the designs use ONLY these plants — the customer's choice
      is binding; empty = we choose from the whole catalog), keep_clear_zones (list of zone ids, confirmed by the customer),
      seed (int, optional — "show me other variations"), image (optional legacy: scanned for zones
      only when keep_clear_zones isn't sent),
      features (optional list of {id, quantity}: furniture and hardscape by engine.feature_kind — seating, accent
      rocks, pots, garden lights, water features; placed first, paid for first, at most MAX_SEATS seats and, of each
      kind, rock_limits / feature_limits(yard area)).
    Always returns 3 designs unless the request is invalid or the anti-abuse limit is hit.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        started = time.monotonic()
        data = request.data

        # 1. Validate — a budget range (budget_min / budget_max); a single `budget` is still accepted
        try:
            if data.get('budget_min') is not None or data.get('budget_max') is not None:
                budget_min, budget_max = int(data.get('budget_min')), int(data.get('budget_max'))
            else:
                budget_min = budget_max = int(data.get('budget'))
            if budget_min <= 0 or budget_max < budget_min or budget_max > 50_000_000:
                raise ValueError
        except (TypeError, ValueError):
            missing = data.get('budget') is None and data.get('budget_min') is None
            msg = 'Budget is a required field.' if missing else 'Budget must be a positive range (budget_min ≤ budget_max).'
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)
        # "installed by our crew" (default) or "plants only — I'll plant them myself"
        installed = str(data.get('install', 'true')).strip().lower() not in ('false', '0', 'no')
        # "Try an example yard" (AI Designer): engine designs only, so it never uses the customer's daily AI designs
        example = str(data.get('example', '')).strip().lower() in ('1', 'true', 'yes')
        if data.get('lot_width') is None or data.get('lot_length') is None:
            return Response({'error': 'Lot width (lot_width) and lot length (lot_length) are required fields.'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            lot_w, lot_l = float(data.get('lot_width')), float(data.get('lot_length'))
            if lot_w <= 0 or lot_l <= 0 or lot_w > 200 or lot_l > 200:
                raise ValueError
        except (TypeError, ValueError):
            return Response({'error': 'Lot width and lot length must be positive numbers (up to 200 m).'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            preferred = [str(p) for p in _parse_list(data.get('preferred_plant_ids'), 'preferred_plant_ids')]
            confirmed_zones = [str(z) for z in _parse_list(data.get('keep_clear_zones'), 'keep_clear_zones')]
            feature_qty = _parse_features(data.get('features'))
            plant_qty = _parse_plant_qty(data.get('plant_qty'), preferred)
            # Groundcover over the beds (groundcover.py): on unless the customer switched it off
            groundcover_on = str(data.get('groundcover', 'auto')).strip().lower() not in ('off', 'false', '0', 'no', 'none')
            # What the customer marked on their yard (photo or plan): site_survey.py
            survey = site_survey.parse(data.get('site_survey'), lot_w, lot_l)
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        try:
            seed = int(data.get('seed') or 0)
        except (TypeError, ValueError):
            seed = 0
        # The yard: how much sun it gets, how much care the owner wants to give, and the lawn
        sun = str(data.get('sun') or '').strip().lower() or None
        maintenance = str(data.get('maintenance') or 'medium').strip().lower()
        new_lawn = str(data.get('lawn') or 'new').strip().lower() != 'keep'
        # Installed: a full garden makeover (site prep, bed soil, a lawn) or planting into the customer's
        # existing garden (compost per planting hole, no ground work)
        scope = str(data.get('scope') or MAKEOVER).strip().lower()
        if scope not in SCOPES:
            return Response({'error': f"scope must be one of {', '.join(SCOPES)}."}, status=status.HTTP_400_BAD_REQUEST)
        if scope == EXISTING:
            new_lawn = False   # nothing is laid: the garden is already there
        if sun not in (None, *SUN_LEVELS) or maintenance not in MAINTENANCE_LEVELS:
            return Response({'error': f"sun must be one of {', '.join(SUN_LEVELS)}; maintenance one of "
                                      f"{', '.join(MAINTENANCE_LEVELS)}."}, status=status.HTTP_400_BAD_REQUEST)
        ps = PricingSettings.current()
        area = site_survey.area(survey, lot_w, lot_l)   # the yard's own shape when it has one
        catalog_items = list(InventoryItem.objects.filter(category='plant', is_active=True))
        items_by_id = {str(i.id): i for i in catalog_items}
        # Groundcovers the customer picked steer the carpet over the beds; they aren't plants to place one by one
        gc_ids = {str(i.id) for i in catalog_items if i.is_groundcover}
        picked_gc = [p for p in preferred if p in gc_ids]
        preferred = [p for p in preferred if p not in gc_ids]
        feature_items = {str(i.id): i for i in InventoryItem.objects.filter(
            id__in=[int(k) for k in feature_qty], category__in=FEATURE_CATEGORIES, is_active=True).exclude(model_file='')}
        missing = [k for k in feature_qty if k not in feature_items]
        if missing:
            return Response({'error': 'Some garden features are no longer available. Please pick them again.'},
                            status=status.HTTP_400_BAD_REQUEST)
        kinds = {k: engine.feature_kind(i) for k, i in feature_items.items()}
        if sum(q for k, q in feature_qty.items() if kinds[k] == 'seat') > MAX_SEATS:
            return Response({'error': f'Choose at most {MAX_SEATS} seats for one seating spot.'},
                            status=status.HTTP_400_BAD_REQUEST)
        max_boulders, max_stones = rock_limits(area)
        limits = feature_limits(area)
        for k, q in feature_qty.items():
            item = feature_items[k]
            if kinds[k] in limits:
                if q > limits[kinds[k]]:
                    return Response({'error': f'For a {area:g} m² yard, choose at most {limits[kinds[k]]} '
                                              f'{FEATURE_LIMIT_NAMES[kinds[k]]} of each kind ({item.name}).'},
                                    status=status.HTTP_400_BAD_REQUEST)
                continue
            if kinds[k] != 'rock':
                continue
            limit, what = (max_stones, 'small stones') if is_small_stone(item) else (max_boulders, 'boulders')
            if q > limit:
                return Response({'error': f'For a {area:g} m² yard, choose at most {limit} {what} of each kind '
                                          f'({item.name}).'}, status=status.HTTP_400_BAD_REQUEST)
        items_by_id.update(feature_items)
        if installed:
            # All-in budget: VAT, design fee, site prep, materials and mobilisation come off first;
            # the rest pays for plants *installed* (plant + planting labour).
            specs = [replace(s, price=installed_price(ps, items_by_id[s.id], scope))
                     for s in engine.specs_from_inventory(catalog_items)]
            fspecs = [replace(s, price=installed_price(ps, items_by_id[s.id], scope))
                      for s in engine.feature_specs_from_inventory(feature_items.values())]

            def to_plants(b, lawn=0.0):
                return plant_budget_from_all_in(b, area, ps, lawn, new_lawn, scope)
        else:
            specs = engine.specs_from_inventory(catalog_items)
            fspecs = engine.feature_specs_from_inventory(feature_items.values())

            def to_plants(b, lawn=0.0):
                return max(0, int(b - ps.shipping_fee))

        # The customer's plant choice is binding: designs use only the chosen plants (engine, AI and repair
        # all work from `specs`). Chosen plants that are sold out or archived are reported on every design.
        selection_notes = []
        if preferred:
            chosen = [s for s in specs if s.id in set(preferred)]
            unavailable = [items_by_id[pid].name if pid in items_by_id else None for pid in preferred
                           if pid not in {s.id for s in chosen}]
            if not chosen:
                return Response({'error': 'None of the plants you chose are available right now. '
                                          'Pick other plants, or clear your selection and we will choose for you.'},
                                status=status.HTTP_400_BAD_REQUEST)
            specs = chosen
            named = sorted(n for n in unavailable if n)
            if unavailable:
                selection_notes.append(
                    f"Left out {', '.join(named) if named else 'a plant you chose'}: not available right now. "
                    "This design uses your other chosen plants.")
        # Plants that suit the yard's sun and the care the owner wants to give (picks are kept, with a note).
        # When the customer told us how the yard faces, sun is worked out spot by spot instead (sun_map.py).
        if survey.get('sun'):
            sun = None
        specs, condition_notes = suit_conditions(specs, sun, maintenance, chosen=bool(preferred))
        selection_notes += condition_notes

        # Each style's beds and lawn: the lawn is priced as turf (or left alone), the beds get soil & mulch,
        # and a low-maintenance garden plants the beds more sparingly. Planned on the customer's own yard (its
        # shape and doors), exactly as the designs are, so the lawn on the quote is the lawn drawn. (Step 4 may
        # pick a smaller bed layout for the budget; these are the styles' normal ones.)
        site_rules = site_survey.rules(survey, lot_w, lot_l)
        plan_site = engine.Site(lot_w, lot_l, (), site_rules)

        def plan_for(style, layout='normal', on=plan_site):
            return engine.garden_plan(style, on, specs, seed, screen=engine.screen_row(specs, plant_qty),
                                      must=engine.tall_picks(specs, preferred, plant_qty, style), layout=layout)

        def cap_for(plan, on=plan_site):
            return engine.low_care_cap(on, plan) if maintenance == 'low' else engine.MAX_PLANTS

        plans = {style: plan_for(style) for style in engine.STYLES}
        lawns = {style: plans[style].lawn_area() if installed else 0.0 for style in engine.STYLES}
        caps = {style: cap_for(plans[style]) for style in engine.STYLES}

        # Out-of-stock features drop out here (and are reported by the engine as left out)
        features = [(f, feature_qty[f.id]) for f in fspecs]
        features += [(engine.PlantSpec(k, i.name, int(i.unit_price) or 1, 0, 1.0, 1.0,
                                       kind=engine.feature_kind(i)), feature_qty[k])
                     for k, i in feature_items.items() if k not in {f.id for f in fspecs}]

        # Three styles for the customer's budget (2026-11-12, was low / middle / top of the range): every design aims
        # at the top of the range and spends it its own way — Minimalist on bolder blocks of a few plants, Lush on
        # abundance. Customers compare styles, not price levels.
        targets = {style: budget_max for style in engine.STYLES}
        range_text = f"₱{budget_min:,}" if budget_min == budget_max else f"₱{budget_min:,}–₱{budget_max:,}"
        budget_warning = None
        if any(s.is_plant for s in specs):
            cheapest = min(s.price for s in specs if s.is_plant)
            if installed:
                basics = {style: float(fixed_costs(ps, area, lawns[style], new_lawn, scope)) for style in engine.STYLES}
                smallest = {style: int(_all_in(b + cheapest * 5, ps)) + 1 for style, b in basics.items()}
            else:
                basics = None
                smallest = {style: int(cheapest * 5 + float(ps.shipping_fee)) for style in engine.STYLES}
            if max(to_plants(budget_max, lawns[style]) for style in engine.STYLES) < cheapest * 5:
                # Not enough for even a small planting: say what it takes instead of returning empty designs
                least = min(smallest.values())
                needed = int(round(least * 1.6, -3)) + 1000
                basics_text = ("crew mobilisation alone comes to about " if scope == EXISTING else
                               "site preparation, soil, the lawn and crew mobilisation alone come to about ")
                why = (basics_text + f"₱{int(_all_in(min(basics.values()), ps)):,}"
                       if installed else f"a small planting starts at about ₱{least:,} including delivery")
                return Response({'error': (
                    f"A {range_text} budget doesn't cover the basics for a {lot_w:g} × {lot_l:g} m garden: {why}. "
                    f"Try a budget of at least ₱{needed:,}"
                    + (" or a smaller area." if installed else ".")), 'min_budget': needed},
                    status=status.HTTP_400_BAD_REQUEST)
            # The low end may be too small on its own: lift it to the smallest workable budget
            targets = {style: max(t, smallest[style]) for style, t in targets.items()}
            if to_plants(budget_max, lawns[AI_STYLE]) < max(5, int(area / 15)) * cheapest:
                budget_warning = ('Budget may be too tight for an area of this size. '
                                  'Consider increasing your budget or choosing low-cost flora.')
        # What the customer asked for by name — amounts of a plant, seats and rocks — is in every design: its
        # installed cost is the least each design's plants get, even past the budget (and the design says so)
        by_spec = {s.id: s for s in specs if s.is_plant}
        asked = int(sum(by_spec[k].price * q for k, q in plant_qty.items() if k in by_spec)
                    + sum(f.price * q for f, q in features))
        # No groundcover in AI designs any more (2026-12-01): every design is a lawn garden with mulched beds (3b).
        # (groundcover.py stays for designs saved before; a groundcover the customer picks is simply left out.)
        gc_sun, gc_shade = None, None
        gc_unit = (max(installed_price(ps, i, scope) if installed else int(i.unit_price)
                       for i in {gc_sun, gc_shade} if i is not None) if gc_sun is not None else 0)

        def money_for(style, plan):
            """A style's money on this plan: (plant budget, over-budget note or None, (bed m², groundcover m², its cost)).
            The lawn and the beds are priced from this plan, so each bed layout gets its own sums.
            A lawn garden's lawn is known only once its plants are placed (the yard less their beds): its plants get
            what is left at either end (the placing beds' lawn, or lawn over the whole yard), so the final quote
            never comes out over the budget, and no groundcover."""
            if plan.layout == engine.LAWN_GARDEN:
                budget = (min(to_plants(targets[style], plan.lawn_area()), to_plants(targets[style], area))
                          if installed else to_plants(targets[style]))
                note = None
                if asked > budget:
                    note = (f"The plants and features you asked for come to ₱{asked:,} installed, more than this "
                            "budget leaves after the site work, so this design goes over your budget to include them.")
                    budget = asked
                return budget, note, (0.0, 0.0, 0)
            budget = to_plants(targets[style], plan.lawn_area() if installed else 0.0)
            note = None
            if asked > budget:
                note = (f"The plants and features you asked for come to ₱{asked:,} installed, more than this "
                        "budget leaves after the site work, so this design goes over your budget to include them.")
                budget = asked
            gc = (0.0, 0.0, 0)
            if gc_sun is not None:
                beds = gcover.bed_area(area, plan, survey)
                cover, cost = gcover.reserve(beds, gc_unit, max(0, budget - asked))   # after their asks
                gc = (beds, cover, cost)
                budget -= cost
            return budget, note, gc

        money = {style: money_for(style, plans[style]) for style in engine.STYLES}
        plant_budgets = {style: m[0] for style, m in money.items()}
        over_notes = {style: m[1] for style, m in money.items() if m[1]}
        gc_plan = {style: m[2][:2] for style, m in money.items()} if gc_sun is not None else {}   # style → (bed m², m² to cover)

        # 1b. Botanical compatibility audit for preferred flora selections
        from .compatibility import evaluate_plant_compatibility, format_compatibility_prompt_note
        preferred_items = [items_by_id[pid] for pid in preferred if pid in items_by_id]
        compat_warnings = evaluate_plant_compatibility(preferred_items)

        # 2. Keep-clear zones: the customer's confirmed choice wins; an image is scanned only as a fallback
        image = request.FILES.get('image')
        if image is not None:
            from .file_checks import image_problem
            problem = image_problem(image)   # never send a non-photo to Gemini
            if problem:
                return Response({'error': f'Yard photo: {problem}'}, status=status.HTTP_400_BAD_REQUEST)
        zone_scan, detected = ('customer', [{'zone': z, 'label': z} for z in confirmed_zones if z in engine.ZONES])
        if not confirmed_zones:
            zone_scan, detected = 'none', []
            if image is not None and ai_mode() != 'engine_only' and gemini_api_key() and not breaker_open():
                found, error = scan_image_zones(image)
                if error in ('quota', 'unavailable'):
                    trip_breaker('RESOURCE_EXHAUSTED PerDay' if error == 'quota' else error)
                zone_scan, detected = ('failed' if error else 'ok'), [z for z in found if z['blocks_planting']]
            elif image is not None:
                zone_scan = 'failed'
        keep_clear = engine.zone_cells([z['zone'] for z in detected])
        # The engine checks the marked areas, trees, gates, screens and views exactly (SiteRules); Gemini, which
        # thinks in grid cells, gets the cells they cover
        site = engine.Site(lot_w, lot_l, keep_clear, site_rules)
        if site.rules.sun:
            share = sun_map.summary(site.rules.sun)
            selection_notes = selection_notes + [
                f"Sun and shade worked out for each spot: about {share['full_sun']:.0%} of your yard gets full sun, "
                f"{share['partial_shade']:.0%} part shade and {share['full_shade']:.0%} shade."]
            hours = [h for row in site.rules.sun for h in row]
            homeless = [s.name for s in specs if s.is_plant and s.id in preferred
                        and not any(sun_map.plant_fits_hours(s.sunlight, h) for h in hours)
                        and s.sunlight != 'full_shade']
            if homeless:
                selection_notes = selection_notes + [
                    f"{', '.join(homeless)} need{'s' if len(homeless) == 1 else ''} more sun than any spot in your yard gets, "
                    'so we left them out.']
        survey_cells = site_survey.keep_clear_cells(survey, site)
        survey_note = site_survey.note(survey)
        if survey_note:
            selection_notes = selection_notes + [survey_note]

        # 3. Anti-abuse limit, then the cache (a cached answer costs nothing)
        key = _cache_key(budget_min, budget_max, installed, round(lot_w, 1), round(lot_l, 1), sorted(preferred),
                         sorted(keep_clear), seed, ps.updated_at, sorted(feature_qty.items()),  # new rates → new estimates
                         sun, maintenance, new_lawn, scope, survey, sorted(plant_qty.items()), groundcover_on, sorted(picked_gc),
                         example)   # an example's engine designs must not answer a real request
        cached = cache.get(key)
        if cached is not None:
            self._log(request, 'cached', zone_scan, 0, started)
            return Response({**cached, 'budget_warning': budget_warning, 'zone_scan': zone_scan})
        if not SmartLayoutThrottle().allow_request(request, self):
            return Response({'error': "You've generated a lot of designs today. Please try again tomorrow, "
                                      "or keep refining your favourite in the 3D Studio."},
                            status=status.HTTP_429_TOO_MANY_REQUESTS)

        # 3b. Every design is a lawn garden (2026-12-01, the user's call: no groundcover, no lawn shapes): lawn over
        # the whole yard and each plant or group in its own mulched bed (plant_beds.py). The plants are placed as in
        # one of the style's bed layouts: of those whose beds stay within engine.LAWN_GARDEN_MAX_BEDS of the yard
        # (a bigger budget buys bigger plants, 4a, not more mulch), the
        # fullest planting, and among plantings within LAYOUT_SPEND_SLACK of it the one with the smallest beds (a
        # small budget's plants stand in groups along the back and the house instead of dotted over the lawn).
        # If every layout's beds are bigger, the one with the smallest beds. Small courtyards (no lawn: planted
        # freely) are unchanged.
        prices = {s.id: s.price for s in specs}
        prices.update({f.id: f.price for f, _ in features})
        tried = {}   # style → the chosen candidate

        def candidate(style, layout):
            plan = plan_for(style, layout, on=site)
            budget, note, gc = money_for(style, plan)
            cap = cap_for(plan, on=site)
            d = engine.generate(style, specs, site, budget, preferred, seed, features, cap, plant_qty, layout=layout)
            spent = sum(prices.get(str(p['plant_id']), 0) for p in d['plants'])
            beds = plant_beds.design_bed_area(d['plants'], items_by_id, lot_w, lot_l, site_rules.outline,
                                              spacing) if plan.lawn else 0.0
            return {'layout': plan.layout, 'plan': plan, 'budget': budget, 'over_note': note, 'cap': cap,
                    'design': d, 'spent': spent, 'beds': beds}

        spacing = {s.id: s.spacing for s in specs}
        for style in engine.STYLES:
            best = candidate(style, f'{engine.LAWN_GARDEN}/normal')
            if best['plan'].lawn:
                tried_all = [best] + [candidate(style, f'{engine.LAWN_GARDEN}/{layout}')
                                      for layout in engine.layouts_for(style, site)[1:]]
                fits = ([c for c in tried_all if c['beds'] <= engine.LAWN_GARDEN_MAX_BEDS * area]
                        or [min(tried_all, key=lambda c: c['beds'])])
                top = max(c['spent'] for c in fits)
                best = min((c for c in fits if c['spent'] >= top * (1 - LAYOUT_SPEND_SLACK)), key=lambda c: c['beds'])
            tried[style] = best
            plans[style] = best['plan']
            lawns[style] = best['plan'].lawn_area() if installed else 0.0
            plant_budgets[style], caps[style] = best['budget'], best['cap']
            over_notes.pop(style, None)
            if best['over_note']:
                over_notes[style] = best['over_note']

        def engine_design(style):
            d = tried[style]['design']
            notes = selection_notes + d['feature_notes'] + ([_LAYOUT_NOTES[d['garden_plan'].get('layout')]]
                                                            if d['garden_plan'].get('layout') in _LAYOUT_NOTES else [])
            return {**d, 'source': 'engine', 'adjustments': notes}

        # 4. Engine designs (always) …
        designs = {}
        for style in ('Symmetrical', 'Minimalist'):
            designs[style] = engine_design(style)

        # … and the AI signature design when everything allows it. Exact amounts are the engine's job (the AI
        # can't be held to them), so with amounts set all three designs are the engine's.
        # Amounts set, or the "Try an example yard" run: engine designs only, no AI call, no quota used
        ai_status = 'disabled' if plant_qty or example else self._ai_status(request)
        adjustments = 0
        if ai_status == 'ok':
            try:
                plan = plans[AI_STYLE]   # the bed layout chosen for the budget (3b): the AI plants that plan
                taken = _feature_cells(specs, site, plant_budgets[AI_STYLE], seed, features, plan)
                raw = call_gemini(gemini_api_key(), _system_instruction(specs, keep_clear | survey_cells | taken, bool(features),
                                                                        _lawn_cells(plan, site) - keep_clear - survey_cells - taken),
                                  _user_prompt(specs, catalog_items, plant_budgets[AI_STYLE], lot_w, lot_l, preferred,
                                               ', '.join(f"{z.get('label')} ({z['zone']})" for z in detected),
                                               installed, format_compatibility_prompt_note(compat_warnings)
                                               + _conditions_note(sun, maintenance, caps[AI_STYLE])))
                plants = expand_grid_coords(raw.get('plants') or [], lot_w, lot_l)
                fixed, notes = engine.repair(plants, specs, site, plant_budgets[AI_STYLE], preferred, seed,
                                             features, AI_STYLE, caps[AI_STYLE], plan=plan)
                adjustments = len(notes)
                layout_note = [_LAYOUT_NOTES[plan.layout]] if plan.layout in _LAYOUT_NOTES else []
                designs[AI_STYLE] = {
                    'design_name': AI_STYLE, 'reasoning': raw.get('reasoning', ''), 'plants': fixed,
                    'source': 'ai', 'adjustments': selection_notes + notes + layout_note, 'budget_note': None,
                    'garden_plan': plan.to_dict(),
                }
            except Exception as e:  # noqa: BLE001
                ai_status = trip_breaker(e)
                ai_status = 'quota' if ai_status == 'quota' else 'error'
        if AI_STYLE not in designs:
            designs[AI_STYLE] = engine_design(AI_STYLE)

        if preferred:
            for d in designs.values():
                if (d.get('budget_note') or '').startswith('Limited stock'):
                    d['budget_note'] = ('We used all the stock of the plants you chose. Add more plants to your '
                                        'selection for a fuller design, or our team can source more.')

        # 4a. More budget than the full beds can take: the garden's trees and shrubs at specimen size (installed jobs;
        # not when the customer's own asks already take the budget past its limit)
        if installed:
            spec_map = {s.id: s for s in specs}
            for style, d in designs.items():
                if style in over_notes:
                    continue
                line = _specimen_upgrade(d, plant_budgets[style], spec_map, items_by_id, prices, ps, scope)
                if line:
                    d['adjustments'] = list(d.get('adjustments') or []) + [line]

        # 4b. Groundcover over each design's beds: the shade one under the crowns of tall plants and kept trees
        if gc_plan:
            specs_by_id = {s.id: s for s in specs}
            spreads = {str(i.id): float(i.mature_spread or i.established_spread or 0) or None for i in catalog_items}
            for style, d in designs.items():
                beds, cover = gc_plan.get(style, (0.0, 0.0))
                d['groundcover'] = gcover.assign(d['plants'] + site_survey.existing_markers(survey), specs_by_id, cover,
                                                 gc_sun, gc_shade, spreads)
                line = gcover.note(d['groundcover'], beds)
                if line:
                    d['adjustments'] = list(d.get('adjustments') or []) + [line]

        # 4c. A lawn garden's lawn: the yard less the beds round its final plants (as the 3D view draws them) and the
        # hard ground the customer marked
        clear = sum(max(0.0, i['x1'] - i['x0']) * max(0.0, i['z1'] - i['z0'])
                    for i in (survey or {}).get('items', []) if i.get('kind') == 'clear')
        for style, d in designs.items():
            gp = d.get('garden_plan') or {}
            if gp.get('layout') != engine.LAWN_GARDEN:
                continue
            outline = [(pt['x'], pt['z']) for pt in gp.get('outline') or []] or None
            beds, edge = plant_beds.design_bed_area(d['plants'], items_by_id, lot_w, lot_l, outline,
                                                    {s.id: s.spacing for s in specs}, edge=True)
            lawn = round(max(0.0, area - beds - clear), 1)
            d['garden_plan'] = {**gp, 'lawn_area': lawn, 'bed_area': round(beds, 1), 'edge_m': edge}
            lawns[style] = lawn if installed else 0.0
            d['groundcover'] = []

        # 5. Price everything from the real price list, add the hidden obstacle markers
        markers = _existing_markers(detected, lot_w, lot_l) + site_survey.existing_markers(survey)
        # Garden features in stock (with a 3D model), for a fully planted design's upgrades
        feature_pool = [(i, installed_price(ps, i, scope) if installed else int(i.unit_price))
                        for i in InventoryItem.objects.filter(category__in=FEATURE_CATEGORIES, is_active=True,
                                                              stock_quantity__gt=0, unit_price__gt=0).exclude(model_file='')]
        ordered = []
        for style in engine.STYLES:
            design = _price(designs[style], items_by_id, area, ps, installed, lawns[style], new_lawn, scope)
            design['target_budget'] = targets[style]
            if style in over_notes:
                design['adjustments'] = [over_notes[style]] + list(design.get('adjustments') or [])
            design['budget_use'] = round(design['total_cost'] / targets[style], 2) if targets[style] else None
            # Fully planted with money to spare: say so, and what it could add (the customer chooses)
            left = targets[style] - design['total_cost']
            if style not in over_notes and left >= max(UPGRADE_MIN, UPGRADE_FROM * targets[style]):
                design['room_left'] = int(left)
                design['upgrades'] = _upgrades(design, ps, installed, scope, items_by_id, feature_pool)
            if preferred and (design.get('budget_note') or '').startswith(FULL_NOTES):
                # The customer's own picks are what's limiting: say which, what the full beds cost, and what helps
                names = sorted({items_by_id[s.id].name for s in specs if s.is_plant and s.id in items_by_id})
                listed = ', '.join(names[:3]) + (f' and {len(names) - 3} more' if len(names) > 3 else '')
                design['budget_note'] = (
                    f"Your chosen plants ({listed}) fill the planting beds at healthy spacing for "
                    f"₱{design['total_cost']:,.0f}, so the rest of your ₱{targets[style]:,.0f} isn't needed. "
                    "To use more of it, add taller or feature plants (each one fills more of the garden), "
                    "or garden features such as benches and rocks.")
            design['plants'] = design['plants'] + markers
            ordered.append(design)

        payload = {
            'designs': ordered,
            'ai_status': ai_status,
            'notice': _NOTICES.get(ai_status) if ai_status != 'ok' else None,
            'detected_zones': [{'zone': z['zone'], 'label': z.get('label', '')} for z in detected],
            'budget_range': {'min': budget_min, 'max': budget_max},
            'install': installed,
            'scope': scope if installed else None,
            'compatibility_warnings': compat_warnings,
            'site_survey': survey,
            # What the design took from the yard photo (lined up, marks on it, what its reading found)
            'photo_basis': site_survey.photo_facts(survey, new_lawn),
        }
        cache.set(key, payload, _CACHE_TTL)
        self._log(request, ai_status, zone_scan, adjustments, started)
        return Response({**payload, 'budget_warning': budget_warning, 'zone_scan': zone_scan})

    def _ai_status(self, request):
        """Whether to call Gemini for this request — checked last, so only real calls use the quota."""
        if ai_mode() == 'engine_only' or not gemini_api_key():
            return 'disabled'
        if breaker_open():
            return 'quota' if cache.get(_BREAKER_KEY) == 'quota' else 'unavailable'
        if not AILayoutThrottle().allow_request(request, self):
            return 'user_quota'
        return 'ok'

    def _log(self, request, ai_status, zone_scan, adjustments, started):
        try:
            LayoutGenerationLog.objects.create(
                user=request.user if request.user.is_authenticated else None, ai_status=ai_status,
                zone_scan=zone_scan, adjustments=adjustments, duration_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception:  # monitoring must never break a design request
            logger.exception('Could not log layout generation')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([ZoneScanThrottle])
def scan_zones(request):
    """
    POST /api/scan-zones/  (multipart: image) → suggested keep-clear zones for the customer to confirm.
    Never fails the flow: if the AI can't scan, the customer marks the zones themselves.
    """
    image = request.FILES.get('image')
    if image is None:
        return Response({'error': 'An image is required (field name: image).'}, status=status.HTTP_400_BAD_REQUEST)
    from .file_checks import image_problem
    problem = image_problem(image)   # never send a non-photo to Gemini (it would bill a PDF happily)
    if problem:
        return Response({'error': problem}, status=status.HTTP_400_BAD_REQUEST)
    if ai_mode() == 'engine_only' or not gemini_api_key() or breaker_open():
        return Response({'status': 'unavailable', 'zones': []})
    found, error = scan_image_zones(image)
    if error in ('quota', 'unavailable'):
        trip_breaker('RESOURCE_EXHAUSTED PerDay' if error == 'quota' else error)
    if error:
        return Response({'status': 'failed', 'zones': []})
    return Response({'status': 'ok', 'zones': [z for z in found if z['blocks_planting']]})


_OBJECTS_CACHE_S = 7 * 24 * 3600   # the same photo is never scanned (or charged) twice in a week


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def photo_objects(request):
    """
    POST /api/photo-objects/  (multipart: image) → {status, objects: [{kind, label, box}]}
    The AI's look at the yard photo: trees, shrubs, structures, paving, water and utilities with their boxes on
    the picture. The browser turns them into spots in the yard with the photo's line-up and offers each one to
    the customer to confirm. status: ok | unavailable (no AI now) | quota (today's scans used) | failed.
    Never fails the flow: without it the photo's colour reading still suggests paving and lawn.
    """
    image = request.FILES.get('image')
    if image is None:
        return Response({'error': 'An image is required (field name: image).'}, status=status.HTTP_400_BAD_REQUEST)
    from .file_checks import image_problem
    problem = image_problem(image)   # never send a non-photo to Gemini
    if problem:
        return Response({'error': problem}, status=status.HTTP_400_BAD_REQUEST)
    image.seek(0)
    data = image.read()
    key = 'photoobj:' + hashlib.sha256(data).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        return Response({'status': 'ok', 'objects': cached})
    if ai_mode() == 'engine_only' or not gemini_api_key() or breaker_open():
        return Response({'status': 'unavailable', 'objects': []})
    if not ZoneScanThrottle().allow_request(request, None):
        return Response({'status': 'quota', 'objects': []})
    found, error = scan_image_objects(data, getattr(image, 'content_type', None) or 'image/jpeg')
    if error in ('quota', 'unavailable'):
        trip_breaker('RESOURCE_EXHAUSTED PerDay' if error == 'quota' else error)
    if error:
        return Response({'status': 'quota' if error == 'quota' else 'unavailable' if error in ('no_key', 'unavailable') else 'failed',
                         'objects': []})
    cache.set(key, found, _OBJECTS_CACHE_S)
    return Response({'status': 'ok', 'objects': found})


class LayoutCheckThrottle(UserRateThrottle):
    scope = 'layout_checks'


class LayoutCheckAnonThrottle(AnonRateThrottle):
    scope = 'layout_checks_anon'


MAX_REVIEW_ITEMS = 500


def _bad(msg):
    return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)


def _layout_request(data, extra_ids=()):
    """Shared body of the layout-review / layout-place requests → (clean plants, site, plan, specs), or a 400."""
    plants = data.get('plants')
    if not isinstance(plants, list) or len(plants) > MAX_REVIEW_ITEMS:
        return _bad(f'plants must be a list of at most {MAX_REVIEW_ITEMS} items.')
    try:
        lot_w, lot_l = float(data.get('lot_width')), float(data.get('lot_length'))
        if not (0 < lot_w <= 200 and 0 < lot_l <= 200):
            raise ValueError
    except (TypeError, ValueError):
        return _bad('Lot width and lot length must be positive numbers (up to 200 m).')
    clean = []
    try:
        for p in plants:
            if not isinstance(p, dict):
                raise ValueError
            if p.get('is_existing'):
                clean.append({'is_existing': True})
                continue
            x, z = float(p['x']), float(p['z'])
            if not (math.isfinite(x) and math.isfinite(z)):
                raise ValueError
            clean.append({'plant_id': str(int(p['plant_id'])), 'x': x, 'z': z,
                          'rotation': float(p.get('rotation') or 0), 'uid': p.get('uid')})
    except (KeyError, TypeError, ValueError):
        return _bad('Each item needs a numeric plant_id and x / z in metres.')
    try:
        zones = [str(z) for z in _parse_list(data.get('keep_clear_zones'), 'keep_clear_zones')]
        plan = engine.GardenPlan.from_dict(data.get('garden_plan') or None)
    except (ValueError, KeyError, TypeError):
        return _bad('keep_clear_zones must be a list and garden_plan a design plan.')
    try:
        survey = site_survey.parse(data.get('site_survey'), lot_w, lot_l)
    except site_survey.SurveyError as e:
        return _bad(str(e))
    ids = {p['plant_id'] for p in clean if 'plant_id' in p} | {str(i) for i in extra_ids}
    items = list(InventoryItem.objects.filter(id__in=ids))
    specs = (engine.specs_from_inventory([i for i in items if i.category == 'plant'], keep_all=True)
             + engine.feature_specs_from_inventory([i for i in items if i.category in ('furniture', 'hardscape')],
                                                   keep_all=True))
    return clean, engine.Site(lot_w, lot_l, engine.zone_cells(zones), site_survey.rules(survey, lot_w, lot_l)), plan, specs


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([LayoutCheckThrottle, LayoutCheckAnonThrottle])
def layout_review(request):
    """
    POST /api/layout-review/  — designer's notes on a design the customer edited in the 3D view.
    Body: {plants: [{plant_id, x, z, rotation?, uid?, is_existing?}], lot_width, lot_length,
           garden_plan?: the design's plan (beds + lawn), keep_clear_zones?: [zone ids], tidy?: bool,
           tidy_uid?: one plant's uid ("Move apart": only that plant moves)}
    → {notes: [{kind, items: [index], uids: [uid], message, short_by_uid: {uid: headline}, advice?}]}; with tidy also
      {moves: [{index, uid, x, z}], tidy_notes: [str]} and notes for the tidied layout.
    Same rules the engine follows (layout_engine.review / tidy), never blocking: the design is theirs.
    """
    parsed = _layout_request(request.data)
    if isinstance(parsed, Response):
        return parsed
    clean, site, plan, specs = parsed
    uid_of = lambda i: clean[i].get('uid')  # noqa: E731
    body = {}
    one = request.data.get('tidy_uid')
    if one not in (None, '') or str(request.data.get('tidy', '')).strip().lower() in ('true', '1', 'yes'):
        only = None
        if one not in (None, ''):
            only = {i for i, p in enumerate(clean) if p.get('uid') == str(one)}
        if only == set():
            moved, tidy_notes = {}, ['That plant is no longer in this design.']
        else:
            moved, tidy_notes = engine.tidy(clean, specs, site, plan, only=only)
        for i, (x, z) in moved.items():
            clean[i] = {**clean[i], 'x': x, 'z': z}
        body['moves'] = [{'index': i, 'uid': uid_of(i), 'x': x, 'z': z} for i, (x, z) in sorted(moved.items())]
        body['tidy_notes'] = tidy_notes
    body['notes'] = [{**{k: v for k, v in n.items() if k != 'short'}, 'uids': [uid_of(i) for i in n['items']],
                      'short_by_uid': {uid_of(i): text for i, text in n.get('short', {}).items() if uid_of(i)}}
                     for n in engine.review(clean, specs, site, plan)]
    return Response(body)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([LayoutCheckThrottle, LayoutCheckAnonThrottle])
def layout_place(request):
    """
    POST /api/layout-place/  — the customer adds one item to a design they are editing.
    Body: the layout-review body + add: catalog id → {plant_id, x, z, rotation} where a designer would
    put it (layout_engine.place_one); 409 with a plain reason when it is out of stock or has no room.
    """
    try:
        add_id = str(int(request.data.get('add')))
    except (TypeError, ValueError):
        return _bad('add must be a catalog item id.')
    parsed = _layout_request(request.data, extra_ids=[add_id])
    if isinstance(parsed, Response):
        return parsed
    clean, site, plan, specs = parsed
    item = InventoryItem.objects.filter(id=add_id, is_active=True).first()
    spec = next((s for s in specs if s.id == add_id), None)
    if item is None or spec is None or not item.model_file:
        return Response({'error': "That item can't be added to a design."}, status=status.HTTP_400_BAD_REQUEST)
    used = sum(1 for p in clean if p.get('plant_id') == add_id)
    if used >= spec.stock:
        return Response({'error': f'We have {spec.stock} {item.name} in stock, and this design already uses '
                                  f"{'it' if spec.stock == 1 else 'them all'}." if spec.stock else
                                  f'{item.name} is out of stock right now.'},
                        status=status.HTTP_409_CONFLICT)
    spot = engine.place_one(clean, specs, site, spec, plan, seed=len(clean))
    if spot is None:
        return Response({'error': f'There is no room left for {item.name}. Remove or move something nearby, '
                                  'then try again.'}, status=status.HTTP_409_CONFLICT)
    rotation = engine.SEAT_FACING if spec.kind == 'seat' else float(random.Random(len(clean)).randrange(0, 360, 15))
    return Response({'plant_id': add_id, 'x': spot[0], 'z': spot[1], 'rotation': rotation})


@api_view(['GET'])
def ai_designer_health(request):
    """GET /api/ai-designer/health/?days=30 — office admin: AI vs smart-layout usage."""
    from .views_api import IsOfficeAdmin
    if not IsOfficeAdmin().has_permission(request, None):
        return Response({'detail': 'Office admins only.'}, status=status.HTTP_403_FORBIDDEN)
    try:
        days = max(1, min(int(request.query_params.get('days', 30)), 365))
    except ValueError:
        days = 30
    runs = LayoutGenerationLog.objects.filter(created_at__gte=timezone.now() - timedelta(days=days))
    by_status = dict(runs.values_list('ai_status').annotate(n=Count('id')))
    total = sum(by_status.values())
    labels = dict(LayoutGenerationLog.AI_STATUS_CHOICES)
    fresh = runs.exclude(ai_status='cached')
    return Response({
        'days': days,
        'total': total,
        'statuses': [{'status': k, 'label': labels.get(k, k), 'count': v} for k, v in
                     sorted(by_status.items(), key=lambda kv: -kv[1])],
        'ai_share': round(by_status.get('ok', 0) / total * 100, 1) if total else None,
        'avg_ms': int(fresh.aggregate(a=Avg('duration_ms'))['a'] or 0),
        'mode': ai_mode(),
        'paused': cache.get(_BREAKER_KEY),
    })
