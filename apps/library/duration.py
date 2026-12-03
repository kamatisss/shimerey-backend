"""
Project length (capstone panel revision 4): how many working days a booking takes, and when it should finish.

  crew-hours   the design's work (pricing.work_quantities: plants by size, m² of prep, beds and turf, metres of
               edging, features) at today's work rates (PricingSettings.hours_*). Designs saved before the work
               block existed are counted from their plant list and dimensions.
  crew         the crew assigned, else the size the lot usually gets (pricing.crew_size_for)
  days         crew-hours ÷ (crew × productive hours a day), as a range: low … high (+25% for weather and site)
  consultation one day, one person · maintenance one day · no design and no fixed default: no estimate

The tracker keeps it in `work_estimate`, and its estimated end date follows it — the high end, counted in working
days from the scheduled date, skipping Sundays and the days blocked in Availability — while end_date_source is
'auto'. A date the office types is never overwritten; clearing it goes back to the estimate.
refresh() runs when a booking is made, its date, design or crew changes, or the office clears its end date.
"""
import datetime

from .models import BlackoutDate, PricingSettings, ProjectTracker
from .pricing import EXISTING, MAKEOVER, crew_size_for, days_for, line_key, split_key, work_hours, work_quantities

OPEN = ('Pending', 'Preparing', 'Installing')
SUNDAY = 6
MAX_DAYS = 60


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def design_area(design):
    dims = (design.dimensions or {}) if design else {}
    return _num(dims.get('width')) * _num(dims.get('length'))


def design_work(design):
    """The design's work block: saved with its estimate, else counted from its plant list and dimensions."""
    est = design.cost_estimate if isinstance(design.cost_estimate, dict) else {}
    if isinstance(est.get('work'), dict):
        return est['work']
    from .models import InventoryItem
    counts = {}
    for row in design.plant_breakdown or []:
        if isinstance(row, dict) and row.get('plant_id') not in (None, ''):
            key = line_key(str(row['plant_id']), row.get('size') or '')
            counts[key] = counts.get(key, 0) + int(_num(row.get('quantity')))
    ids = [int(split_key(k)[0]) for k in counts if split_key(k)[0].isdigit()]
    items = {str(i.id): i for i in InventoryItem.objects.filter(id__in=ids)}
    scope = est.get('scope') if est.get('scope') in (MAKEOVER, EXISTING) else MAKEOVER
    return work_quantities(counts, items, design_area(design), scope=scope)


def estimate(booking, crew_count=None, ps=None):
    """{crew_hours, crew_count, low, high} for this booking, or None when there is nothing to go on."""
    ps = ps or PricingSettings.current()
    service = (booking.service_type or '').lower()
    if service.startswith('consultation'):
        return {'crew_hours': float(ps.productive_hours_per_day) / 2, 'crew_count': 1, 'low': 1, 'high': 1}
    design = booking.design
    if design is not None:
        hours = work_hours(design_work(design), ps)
        if hours > 0:
            assigned = booking.assigned_crew.count() if booking.pk else 0
            return days_for(hours, crew_count or assigned or crew_size_for(design_area(design)), ps)
    if service == 'maintenance':
        return {'crew_hours': float(ps.productive_hours_per_day), 'crew_count': 1, 'low': 1, 'high': 1}
    return None


def by_crew_size(booking, sizes=(1, 2, 3, 4), ps=None):
    """{crew size: {low, high}} for the crew picker ("2 crew → about 5 days"), or {} without an estimate."""
    ps = ps or PricingSettings.current()
    base = estimate(booking, ps=ps)
    if not base or (booking.service_type or '').lower().startswith('consultation') or booking.design is None:
        return {}
    out = {}
    for n in sizes:
        d = days_for(base['crew_hours'], n, ps)
        if d:
            out[n] = {'low': d['low'], 'high': d['high']}
    return out


def finish_date(start, working_days):
    """The last of `working_days` working days from `start` (Sundays and blocked days don't count)."""
    if not start or not working_days:
        return None
    blocked = set(BlackoutDate.objects.filter(date__gte=start, date__lte=start + datetime.timedelta(days=MAX_DAYS * 2))
                  .values_list('date', flat=True))
    day, left = start, int(working_days)
    for _ in range(MAX_DAYS * 2):
        if day.weekday() != SUNDAY and day not in blocked:
            left -= 1
            if left <= 0:
                return day
        day += datetime.timedelta(days=1)
    return day


def refresh(booking):
    """Re-estimate an open booking and, while its end date is automatic, move the end date with it."""
    if booking.status not in OPEN:
        return None
    tracker = ProjectTracker.objects.filter(booking=booking).first()
    if tracker is None:
        return None
    est = estimate(booking)
    changes = {'work_estimate': est}
    if tracker.end_date_source == 'auto':
        changes['estimated_end_date'] = finish_date(booking.scheduled_date, est['high']) if est else None
    ProjectTracker.objects.filter(pk=tracker.pk).update(**changes)
    return est
