"""
The mulched beds of a lawn garden (layout_engine.LAWN_GARDEN): lawn over the whole yard, and each plant (or group of
plants close together) in its own bed with a smooth, rounded edge. A Python copy of the frontend's
src/data/plantBeds.js, so the lawn on the quote is the lawn the 3D view draws: same grid (PPM), same bed round each
plant, same blur-and-threshold that joins neighbouring beds. Keep the two in step.

Lot metres: x 0..W left → right, z 0..L back → front.
"""
import math

import numpy as np

PPM = 16            # grid cells per metre (plantBeds.js PPM)
MARGIN = 0.25       # m of bed beyond a plant's grown spread
MIN_R = 0.35        # m: the smallest bed round a plant
# m: the largest bed round one plant in a lawn garden. A tree or palm in a lawn gets a mulch ring (~2.5 m across:
# no mower or trimmer against the trunk, no grass fighting its roots), not a bed the size of its crown; grass grows
# under a light canopy. Shrubs' beds stay sized to their grown spread, so the grown plant covers its bed.
RING_MAX = 1.25
# A lawn garden's bed is cut for the plant as established (catalog established_spread, its ~2-year size), not fully
# grown: the grass comes up to the young planting instead of a ring of bare mulch, and the edge is cut back as the
# shrub grows (maintenance). Plants spaced for their grown size still share one bed when their beds nearly touch.
# m: a lawn garden leaves no grass strip narrower than a mower between a bed and the yard's edge (wall, fence, house)
# or between two beds: it would be trimmed by hand every week. Such strips become bed.
MOW = 0.6
POCKET = 2.0        # m²: a patch of lawn cut off from the rest and smaller than this becomes bed too
JOIN = 0.3          # m: blur radius (beds within about twice this of each other merge into one)
THRESHOLD = 0.38    # blurred value above which a cell is bed (plantBeds.js: alpha (v - 0.32) / 0.12 > 0.5)


def _js_round(v):
    return int(math.floor(v + 0.5))


def _blur(a, rad):
    """Box blur, edge-clamped, two passes of rows then columns (plantBeds.js blur)."""
    k = 2 * rad + 1
    for _ in range(2):
        for axis in (1, 0):
            pad = [(0, 0), (0, 0)]
            pad[axis] = (rad + 1, rad)
            c = np.cumsum(np.pad(a, pad, mode='edge'), axis=axis, dtype=np.float64)
            hi = np.take(c, np.arange(k, k + a.shape[axis]), axis=axis)
            lo = np.take(c, np.arange(0, a.shape[axis]), axis=axis)
            a = (hi - lo) / k
    return a


def _inside(outline, xs, zs):
    """Even-odd test of every grid centre against the yard's outline [(x, z), …]."""
    X, Z = np.meshgrid(xs, zs)
    c = np.zeros(X.shape, dtype=bool)
    pts = list(outline)
    for (ax, az), (bx, bz) in zip(pts, pts[-1:] + pts[:-1]):
        if az == bz:
            continue
        cross = (az > Z) != (bz > Z)
        c ^= cross & (X < (bx - ax) * (Z - az) / (bz - az) + ax)
    return c


def _fill_strips(bed, yard, cells):
    """Lawn runs shorter than `cells` along a row or column, with bed on one side and bed or the yard's edge on the
    other, become bed (plantBeds.js fillStrips). Rows and columns are both read from the same starting mask."""
    out = bed.copy()
    for grid, target, yd in ((bed, out, yard), (bed.T, out.T, yard.T)):
        n = grid.shape[1]
        lawn = ~grid & yd
        edges = np.diff(np.pad(lawn, ((0, 0), (1, 1))).astype(np.int8), axis=1)
        for j in np.flatnonzero(lawn.any(axis=1)):
            starts, ends = np.flatnonzero(edges[j] == 1), np.flatnonzero(edges[j] == -1)   # runs [start, end)
            for a, b in zip(starts, ends):
                if b - a < cells and ((a > 0 and grid[j, a - 1]) or (b < n and grid[j, b])):
                    target[j, a:b] = True
    return out & yard


def _fill_pockets(bed, yard, cells):
    """Lawn patches (4-connected) of fewer than `cells` cells become bed (plantBeds.js fillPockets). Labelled by
    row runs joined with union-find, so a big lot stays fast."""
    lawn = ~bed & yard
    edges = np.diff(np.pad(lawn, ((0, 0), (1, 1))).astype(np.int8), axis=1)
    runs, parent = [], []   # runs: (row, start, end)

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    prev = []
    for j in range(lawn.shape[0]):
        cur = []
        for a, b in zip(np.flatnonzero(edges[j] == 1), np.flatnonzero(edges[j] == -1)):
            k = len(runs)
            runs.append((j, a, b))
            parent.append(k)
            for q in prev:
                _, qa, qb = runs[q]
                if qa < b and a < qb:   # overlapping in x: touching rows
                    ra, rb = find(k), find(q)
                    if ra != rb:
                        parent[ra] = rb
            cur.append(k)
        prev = cur
    size = {}
    for k, (_, a, b) in enumerate(runs):
        r = find(k)
        size[r] = size.get(r, 0) + (b - a)
    out = bed.copy()
    for k, (j, a, b) in enumerate(runs):
        if size[find(k)] < cells:
            out[j, a:b] = True
    return out


def _edge_length(bed, yard):
    """Metres of bed edge against the lawn (not the yard's own edge): cell sides between bed and lawn, times π/4 for
    the staircase a curve makes on the grid (plantBeds.js edgeLength)."""
    lawn = ~bed & yard
    sides = (np.count_nonzero(bed[:, 1:] & lawn[:, :-1]) + np.count_nonzero(bed[:, :-1] & lawn[:, 1:])
             + np.count_nonzero(bed[1:, :] & lawn[:-1, :]) + np.count_nonzero(bed[:-1, :] & lawn[1:, :]))
    return round(sides / PPM * math.pi / 4, 1)


def bed_area(plants, width, length, outline=None, ring=RING_MAX, edge=False):
    """m² of mulched bed round these plants: [(x, z, grown spread m)]. outline: the yard's shape or None.
    ring: the largest bed radius round one plant (None: its whole spread, as the Studio draws hand-made designs);
    with a ring (a lawn garden) no grass strip narrower than MOW is left either.
    edge: return (m², metres of bed edge against the lawn) instead."""
    pts = [(float(x), float(z), float(s or 0)) for x, z, s in plants
           if math.isfinite(float(x)) and math.isfinite(float(z))]
    if not pts or width <= 0 or length <= 0:
        return (0.0, 0.0) if edge else 0.0
    mw, mh = max(4, _js_round(width * PPM)), max(4, _js_round(length * PPM))
    raw = np.zeros((mh, mw), dtype=np.float64)
    xs = (np.arange(mw) + 0.5) / PPM
    zs = (np.arange(mh) + 0.5) / PPM
    for x, z, spread in pts:
        r = max(MIN_R, spread / 2 + MARGIN)
        if ring:
            r = max(MIN_R, min(ring, r))
        i0, i1 = max(0, math.floor((x - r) * PPM)), min(mw - 1, math.ceil((x + r) * PPM))
        j0, j1 = max(0, math.floor((z - r) * PPM)), min(mh - 1, math.ceil((z + r) * PPM))
        if i0 > i1 or j0 > j1:
            continue
        dx = xs[i0:i1 + 1][None, :] - x
        dz = zs[j0:j1 + 1][:, None] - z
        raw[j0:j1 + 1, i0:i1 + 1][dx * dx + dz * dz <= r * r] = 1.0
    bed = _blur(raw, _js_round(JOIN * PPM)) > THRESHOLD
    yard = _inside(outline, xs, zs) if outline and len(outline) >= 3 else np.ones(bed.shape, dtype=bool)
    bed &= yard
    if ring:
        bed = _fill_strips(bed, yard, _js_round(MOW * PPM))
        bed = _fill_pockets(bed, yard, _js_round(POCKET * PPM * PPM))
    area = round(float(bed.sum()) / (PPM * PPM), 2)
    return (area, _edge_length(bed, yard)) if edge else area


def design_bed_area(plants, items_by_id, width, length, outline=None, spacing=None, edge=False):
    """bed_area for a lawn garden's placed items: its plants only (not kept trees, features or groundcover), each
    with its established spread (else its grown spread, else its planting distance: plantBeds.lawnBedSpread)."""
    rows = []
    for p in plants:
        if p.get('is_existing') or 'x' not in p or 'z' not in p:
            continue
        item = items_by_id.get(str(p.get('plant_id')))
        if item is None or (item.category or 'plant') != 'plant' or getattr(item, 'is_groundcover', False):
            continue
        spread = float(item.established_spread or item.mature_spread or 0) or (spacing or {}).get(str(item.id)) or 1.0
        rows.append((p['x'], p['z'], spread))
    return bed_area(rows, width, length, outline, edge=edge)
