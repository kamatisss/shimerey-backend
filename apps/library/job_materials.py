"""
Job materials (capstone panel revision 1): the crew check stock out when they load the truck, and bring leftovers back.

  planned    what the booked design places (field_work.materials_for)
  job_out    the crew took it for this job: available −n, shelf −n   (only units for sale: never ones held for orders)
  job_return leftovers back in the yard:       available +n, shelf +n   (at most what is still out)
  job_lost   died, broke or was lost on site: no stock change (it already left with job_out); `units` says how many
  out        taken − returned: on site now · planted = out − damaged · over plan = planted − planned

Stock is taken at checkout, not when the booking is made (the shop isn't blocked by a job booked weeks ahead).
Every row is a StockMovement linked to the booking, so the Inventory history shows "Job #12 · Juan" next to orders.
A checkout is all or nothing: one short line refuses the whole load, so the truck list and the ledger never disagree.
Requests carry an Idempotency-Key from the crew outbox (offline.py), so a resend never takes stock twice.
"""
from collections import defaultdict

from django.db import transaction
from django.db.models import F, Sum

from . import activity, notifications
from .inventory import record
from .models import InventoryItem, StockMovement

CHECKOUT_STATUSES = ('Preparing', 'Installing')
RETURN_STATUSES = ('Preparing', 'Installing', 'For Review')
MAX_LINE = 1000
JOB_REASONS = ('job_out', 'job_return', 'job_lost')


class MaterialsError(ValueError):
    pass


def _name(user):
    return (user.get_full_name() or user.username) if user else ''


def _display(name):
    from .reviews import display_name   # here, not at the top: reviews → views_api → this would loop
    return display_name(name)


def planned(booking):
    """{item id: quantity} the design places."""
    from .field_work import materials_for
    return {int(r['product_id']): r['quantity'] for r in materials_for(booking.design) if str(r['product_id']).isdigit()}


def totals(booking):
    """{item id: {taken, returned, damaged}} from the ledger."""
    out = defaultdict(lambda: {'taken': 0, 'returned': 0, 'damaged': 0})
    rows = (StockMovement.objects.filter(booking=booking, reason__in=JOB_REASONS)
            .values('item_id', 'reason').annotate(n=Sum('change'), u=Sum('units')))
    for r in rows:
        t = out[r['item_id']]
        if r['reason'] == 'job_out':
            t['taken'] += -(r['n'] or 0)
        elif r['reason'] == 'job_return':
            t['returned'] += r['n'] or 0
        else:
            t['damaged'] += r['u'] or 0
    return out


def summary(booking):
    """The Materials panel: one row per item planned or touched, the history, and what doesn't add up."""
    plan = planned(booking)
    ledger = totals(booking)
    ids = set(plan) | set(ledger)
    items = {i.id: i for i in InventoryItem.objects.filter(id__in=ids)}
    rows = []
    for item_id in ids:
        item = items.get(item_id)
        if item is None:
            continue
        t = ledger.get(item_id, {'taken': 0, 'returned': 0, 'damaged': 0})
        p = plan.get(item_id, 0)
        out = t['taken'] - t['returned']
        planted = max(out - t['damaged'], 0)
        rows.append({
            'item_id': item_id, 'name': _display(item.name), 'category': item.category,
            'thumbnail': (item.thumbnail.url if item.thumbnail else item.image_url) or '',
            'planned': p, 'taken': t['taken'], 'returned': t['returned'], 'damaged': t['damaged'],
            'out': out, 'left_to_take': max(p - t['taken'], 0), 'over_plan': max(planted - p, 0),
            'extra': p == 0, 'available_now': item.stock_quantity,
        })
    order = {'plant': 0, 'hardscape': 1, 'furniture': 2}
    rows.sort(key=lambda r: (r['extra'], order.get(r['category'], 3), r['name']))
    history = [{
        'id': m.id, 'at': m.created_at, 'reason': m.reason, 'reason_label': m.get_reason_display(),
        'item_id': m.item_id, 'item_name': _display(m.item.name),
        'quantity': m.units if m.reason == 'job_lost' else abs(m.change),
        'note': m.note, 'user_name': _name(m.user),
    } for m in StockMovement.objects.filter(booking=booking, reason__in=JOB_REASONS)
        .select_related('item', 'user').order_by('-created_at', '-id')[:100]]
    return {
        'booking': booking.id, 'status': booking.status, 'rows': rows, 'history': history,
        'taken_any': any(r['taken'] for r in rows), 'still_out': sum(r['out'] for r in rows),
        'unaccounted': unaccounted(rows),
        'can_checkout': booking.status in CHECKOUT_STATUSES, 'can_return': booking.status in RETURN_STATUSES,
    }


def unaccounted(rows):
    """'2 Areca Palm not accounted for': taken, not returned, not lost on site, and more than the design needs."""
    return [f'{r["over_plan"]} {r["name"]}' for r in rows if r['over_plan'] > 0]


def _lines(lines, field='quantity', allow_zero=False):
    """[{item_id, quantity}] → {item id: quantity}, the same item twice added up. Raises MaterialsError."""
    if not isinstance(lines, list) or not lines:
        raise MaterialsError('Add at least one item.')
    out = {}
    for line in lines:
        if not isinstance(line, dict):
            raise MaterialsError('Each line needs an item and a quantity.')
        try:
            item_id = int(line.get('item_id'))
            qty = int(line.get(field) or 0)
        except (TypeError, ValueError):
            raise MaterialsError('Each line needs an item and a whole-number quantity.')
        if qty < 0 or qty > MAX_LINE or (qty == 0 and not allow_zero):
            raise MaterialsError(f'Enter a quantity from 1 to {MAX_LINE:,}.')
        out[item_id] = out.get(item_id, 0) + qty
    return out


def _lock(ids):
    """The items, locked in id order (the same order everywhere, so two checkouts can't deadlock)."""
    items = {i.pk: i for i in InventoryItem.objects.select_for_update().filter(pk__in=ids).order_by('pk')}
    missing = set(ids) - set(items)
    if missing:
        raise MaterialsError('One of these items is no longer in the catalog. Refresh and try again.')
    return items


def checkout(booking, user, lines, note=''):
    """Take stock for the job. All or nothing. Returns {'movements': [...], 'extra': [names]}."""
    if booking.status not in CHECKOUT_STATUSES:
        raise MaterialsError(f'Stock can be taken only for a confirmed job that has not been submitted '
                             f'(this one is {booking.status}).')
    want = _lines(lines)
    note = ' '.join(str(note or '').split())[:120]
    plan = planned(booking)
    with transaction.atomic():
        items = _lock(want)
        short = []
        for item_id, qty in want.items():
            item = items[item_id]
            if qty > item.stock_quantity:
                held = f' ({item.reserved_quantity} more held for shop orders)' if item.reserved_quantity else ''
                short.append(f'Only {max(item.stock_quantity, 0)} {_display(item.name)} in stock{held}, not {qty}')
        if short:
            raise MaterialsError('; '.join(short) + '. Nothing was taken. Take less, or ask the office for a stock count.')
        movements, extra = [], []
        for item_id, qty in want.items():
            item = items[item_id]
            InventoryItem.objects.filter(pk=item.pk).update(stock_quantity=F('stock_quantity') - qty)
            item.refresh_from_db(fields=['stock_quantity', 'reserved_quantity'])
            text = f'Job #{booking.id}' + (f' · {note}' if note else '')
            if item_id not in plan:
                extra.append(f'{qty} {_display(item.name)}')
                text += ' · extra, not in the plan'
            record(item, -qty, 'job_out', user=user, note=text, booking=booking)
            movements.append(item_id)
        activity.record(user, 'work', 'job_checkout',
                        f'{_name(user)} took stock for booking #{booking.id}: '
                        + ', '.join(f'{q} {_display(items[i].name)}' for i, q in want.items()),
                        link=notifications.booking_office_path(booking.id), booking=booking.id,
                        lines={str(k): v for k, v in want.items()})
        if extra:
            notifications.materials_extra(booking, user, extra)
    return {'items': movements, 'extra': extra}


def give_back(booking, user, lines, note='', office=False):
    """Leftovers back to the yard (+stock), and units lost on site (recorded, no stock change).
    lines: [{item_id, quantity (returned), damaged}] — a line may have only one of the two.
    The office may record it in any status (a job cancelled after the truck was loaded); the crew while it's open."""
    if not office and booking.status not in RETURN_STATUSES:
        raise MaterialsError(f'Returns are recorded while the job is open or waiting for sign-off '
                             f'(this one is {booking.status}). Ask the office.')
    back = _lines(lines, 'quantity', allow_zero=True)
    lost = _lines(lines, 'damaged', allow_zero=True)
    if not any(back.values()) and not any(lost.values()):
        raise MaterialsError('Enter how many came back, or how many were lost on site.')
    note = ' '.join(str(note or '').split())[:120]
    with transaction.atomic():
        items = _lock(set(back) | set(lost))
        ledger = totals(booking)   # read under the item locks: two returns at once can't both pass
        for item_id in items:
            t = ledger.get(item_id, {'taken': 0, 'returned': 0, 'damaged': 0})
            still_out = t['taken'] - t['returned'] - t['damaged']
            n = back.get(item_id, 0) + lost.get(item_id, 0)
            if n > still_out:
                name = _display(items[item_id].name)
                raise MaterialsError(f'Only {max(still_out, 0)} {name} are still out for this job, not {n}. '
                                     'Nothing was saved.')
        for item_id, item in items.items():
            qty, gone = back.get(item_id, 0), lost.get(item_id, 0)
            if qty:
                InventoryItem.objects.filter(pk=item.pk).update(stock_quantity=F('stock_quantity') + qty)
                item.refresh_from_db(fields=['stock_quantity', 'reserved_quantity'])
                record(item, qty, 'job_return', user=user, note=f'Job #{booking.id}' + (f' · {note}' if note else ''),
                       booking=booking)
            if gone:
                StockMovement.objects.create(item=item, change=0, quantity_after=item.stock_quantity, shelf_change=0,
                                             reserved_after=item.reserved_quantity, reason='job_lost', user=user,
                                             units=gone, booking=booking,
                                             note=(f'Job #{booking.id}' + (f' · {note}' if note else ''))[:200])
        activity.record(user, 'work', 'job_return',
                        f'{_name(user)} recorded leftovers for booking #{booking.id}: '
                        + ', '.join(f'{back.get(i, 0)} back' + (f', {lost[i]} lost' if lost.get(i) else '')
                                    + f' {_display(items[i].name)}' for i in items),
                        link=notifications.booking_office_path(booking.id), booking=booking.id)
    return True


def short_for_upcoming(days=7, today=None):
    """
    Office: items the confirmed jobs of the next `days` days still need (planned − already taken) beyond what is in
    stock now. A calculation, not a reservation: the shop can still sell these.
    """
    import datetime
    from django.utils import timezone
    from .models import ServiceBooking
    today = today or timezone.localdate()
    jobs = (ServiceBooking.objects.filter(status__in=CHECKOUT_STATUSES, scheduled_date__range=(today, today + datetime.timedelta(days=days)))
            .select_related('design').order_by('scheduled_date', 'id'))
    need, by_item = defaultdict(int), defaultdict(list)
    for job in jobs:
        ledger = totals(job)
        for item_id, qty in planned(job).items():
            left = qty - ledger.get(item_id, {}).get('taken', 0)
            if left > 0:
                need[item_id] += left
                by_item[item_id].append({'booking': job.id, 'date': job.scheduled_date, 'quantity': left})
    items = {i.id: i for i in InventoryItem.objects.filter(id__in=need)}
    rows = []
    for item_id, n in need.items():
        item = items.get(item_id)
        if item and n > item.stock_quantity:
            rows.append({'item_id': item_id, 'name': _display(item.name), 'needed': n, 'in_stock': item.stock_quantity,
                         'short': n - max(item.stock_quantity, 0), 'jobs': by_item[item_id]})
    rows.sort(key=lambda r: (-r['short'], r['name']))
    return {'days': days, 'jobs': jobs.count(), 'rows': rows}

