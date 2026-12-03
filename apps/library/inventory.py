"""
Stock changes — one place, so every change is recorded (StockMovement) and none can overwrite another.

Staff never type a new stock number over the old one (an order placed while the edit form was open
used to be silently undone). They record what happened instead:
  restock  +N   a delivery arrived
  damaged  −N   plants died, items broke or went missing
  count    =N   a stock count found N on hand (the difference is recorded)
Every change runs under a row lock on the item.

Orders (capstone panel revision 6, "packing should reflect inventory instantly"):
  stock_quantity     available to sell (the shop, the AI Designer and checkout read only this)
  reserved_quantity  sold but not packed yet: still on the shelf, no longer for sale
  on the shelf       = both: what a stock count finds
  checkout  → sale      available −n, held +n        (nothing can be sold twice, even before payment)
  packed    → packed    held −n: the shelf drops the moment the office packs it (status Shipped)
  cancelled or expired before packing → released   held −n, available +n
  cancelled after packing (goods come back) → returned   available +n, shelf +n
  delivered, refunded → no stock change
Order.stock_state says what each order holds, so nothing is given back twice or taken for an order that never held it.
"""
import re

from django.db import transaction
from django.db.models import F, Q, TextField
from django.db.models.functions import Cast

from . import notifications
from .models import InventoryItem, StockMovement

STAFF_REASONS = ('restock', 'damaged', 'count')
MODEL_NAME = re.compile(r'^[a-z0-9][a-z0-9_-]{0,90}\.glb$')


class StockError(ValueError):
    pass


def record(item, change, reason, user=None, note='', order=None, shelf_change=None, booking=None):
    """Log a change already applied to `item` (its stock_quantity and reserved_quantity are the new totals).
    shelf_change defaults to change: restocks, damage and counts move the shelf and what is for sale alike."""
    StockMovement.objects.create(item=item, change=change, quantity_after=item.stock_quantity,
                                 shelf_change=change if shelf_change is None else shelf_change,
                                 reserved_after=item.reserved_quantity, reason=reason, user=user, note=note[:200],
                                 order=order, booking=booking)
    warn_if_low(item, change)


def warn_if_low(item, change):
    """Tell the office (the bell) when this change took the item down to its low-stock level, or out of stock: once
    each time it crosses the line, so the sales after it don't repeat the alert, and a restock starts it afresh.
    Every stock decrease passes here (record: sales; adjust: damage and stock counts); edits can't change stock."""
    if change >= 0 or not item.is_active:
        return
    after = item.stock_quantity
    before = after - change
    if after <= 0 < before:
        notifications.stock_low(item, out=True)
    elif after <= item.reorder_level < before:
        notifications.stock_low(item)


def adjust(item_id, reason, quantity, user, note=''):
    """Apply a staff stock change. Returns the movement; raises StockError with a readable message."""
    if reason not in STAFF_REASONS:
        raise StockError('Choose restock, damaged or stock count.')
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        raise StockError('Enter a whole number of units.')
    if quantity < 0 or quantity > 100000:
        raise StockError('Enter a number from 0 to 100,000.')
    with transaction.atomic():
        item = InventoryItem.objects.select_for_update().get(pk=item_id)
        if reason == 'restock':
            if quantity == 0:
                raise StockError('Enter how many units arrived.')
            change = quantity
        elif reason == 'damaged':
            if quantity == 0:
                raise StockError('Enter how many units were damaged or lost.')
            if quantity > item.stock_quantity:
                held = f' {item.reserved_quantity} more are held for orders not packed yet.' if item.reserved_quantity else ''
                raise StockError(f'Only {item.stock_quantity} in stock: you can remove at most that many.{held}')
            change = -quantity
        else:   # count: the number actually on the shelf, units held for orders included
            if quantity < item.reserved_quantity:
                raise StockError(f'{item.reserved_quantity} units are held for orders not packed yet, so at least that '
                                 'many should be on the shelf. Count again, or pack or cancel those orders first.')
            change = quantity - item.on_shelf
            if change == 0:
                raise StockError(f'There are already {quantity} on the shelf. Nothing to change.')
        InventoryItem.objects.filter(pk=item.pk).update(stock_quantity=F('stock_quantity') + change)
        item.refresh_from_db(fields=['stock_quantity', 'reserved_quantity'])
        movement = StockMovement.objects.create(item=item, change=change, quantity_after=item.stock_quantity,
                                                shelf_change=change, reserved_after=item.reserved_quantity,
                                                reason=reason, user=user, note=str(note or '').strip()[:200])
        warn_if_low(item, change)
    return movement


# ── Orders: held at checkout, off the shelf when packed ──

def _order_lines(order):
    """{item id: quantity} for the order's lines whose item still exists, and those items locked (in id order)."""
    lines = {}
    for oi in order.items.all():
        if oi.item_id:
            lines[oi.item_id] = lines.get(oi.item_id, 0) + oi.quantity
    items = {i.pk: i for i in InventoryItem.objects.select_for_update().filter(pk__in=lines).order_by('pk')}
    return lines, items


def _set_state(order, state):
    from .models import Order
    order.stock_state = state
    Order.objects.filter(pk=order.pk).update(stock_state=state)


def hold_for_order(item, quantity, order, user=None):
    """Checkout, inside its transaction with `item` locked: take `quantity` from what is for sale and hold it."""
    item.stock_quantity -= quantity
    item.reserved_quantity += quantity
    item.save(update_fields=['stock_quantity', 'reserved_quantity'])
    record(item, -quantity, 'sale', user=user, note=f'Order #{order.id}', order=order, shelf_change=0)


def pack_order(order, user=None):
    """
    The office packed the order (status Shipped): its items leave the shelf now. Call inside a transaction.
    A held order takes its units from the hold. An order that holds nothing (demo data, or paid after its hold was
    given back and stock ran short) takes them from what is for sale, as far as there is any.
    """
    if order.stock_state == 'packed':
        return
    held = order.stock_state == 'reserved'
    lines, items = _order_lines(order)
    for item_id, qty in lines.items():
        item = items.get(item_id)
        if item is None:
            continue
        from_hold = min(qty, item.reserved_quantity) if held else 0
        from_sale = min(qty - from_hold, max(0, item.stock_quantity))
        item.reserved_quantity -= from_hold
        item.stock_quantity -= from_sale
        item.save(update_fields=['stock_quantity', 'reserved_quantity'])
        record(item, -from_sale, 'packed', user=user, note=f'Order #{order.id}', order=order,
               shelf_change=-(from_hold + from_sale))
    _set_state(order, 'packed')


def release_order(order, why, user=None):
    """
    The order is cancelled, expired or deleted: give back what it holds. Before packing, the held units go back on
    sale (released); after packing, the goods come back to the shelf (returned). Nothing for an order holding none.
    Call inside a transaction, before the order's status changes.
    """
    state = order.stock_state
    if state not in ('reserved', 'packed'):
        return
    lines, items = _order_lines(order)
    for item_id, qty in lines.items():
        item = items.get(item_id)
        if item is None:
            continue
        if state == 'reserved':
            item.reserved_quantity -= min(qty, item.reserved_quantity)
            item.stock_quantity += qty
            item.save(update_fields=['stock_quantity', 'reserved_quantity'])
            record(item, qty, 'released', user=user, note=f'Order #{order.id} {why}', order=order, shelf_change=0)
        else:
            item.stock_quantity += qty
            item.save(update_fields=['stock_quantity'])
            record(item, qty, 'returned', user=user, note=f'Order #{order.id} {why}', order=order, shelf_change=qty)
    _set_state(order, 'released')


def hold_again(order):
    """
    Paid after its hold was given back (expired or cancelled): hold its items again if every line is still for
    sale. Returns the names of the items now short (then nothing is taken, and the office decides: restock or refund),
    or None for an order that never held stock (nothing to hold again: the office checks the stock itself).
    """
    if order.stock_state != 'released':
        return None
    lines, items = _order_lines(order)
    short = [items[i].name for i, qty in lines.items() if i in items and items[i].stock_quantity < qty]
    if short:
        return short
    for item_id, qty in lines.items():
        item = items.get(item_id)
        if item is not None:
            item.stock_quantity -= qty
            item.reserved_quantity += qty
            item.save(update_fields=['stock_quantity', 'reserved_quantity'])
            record(item, -qty, 'sale', note=f'Order #{order.id} paid late: held again', order=order, shelf_change=0)
    _set_state(order, 'reserved')
    return []


# ── Where an item is still used (the office's archive / delete confirms) ──

ID_KEYS = ('plant_id', 'productId', 'product_id')


def _mentions(value, key):
    """True if this JSON (a design's placed items or plant list, a design review snapshot) places the item."""
    if isinstance(value, dict):
        if any(str(value.get(k)) == key for k in ID_KEYS if value.get(k) not in (None, '')):
            return True
        return any(_mentions(v, key) for v in value.values())
    if isinstance(value, list):
        return any(_mentions(v, key) for v in value)
    return False


def _count_json(model, field, key):
    """Rows of `model` whose JSON `field` places the item: narrowed by the stored text, then matched exactly."""
    rows = model.objects.annotate(_t=Cast(field, TextField())).filter(_t__contains=key).values_list(field, flat=True)
    return sum(1 for value in rows.iterator() if _mentions(value, key))


def usage_of(item):
    """{orders {total, open}, reviews, designs, stock {quantity, value}, stock_moves, in_use} for one item."""
    from .models import DesignReview, GardenDesign, Order
    key = str(item.id)
    lines = Order.objects.filter(items__item=item).distinct()
    orders = {'total': lines.count(), 'open': lines.exclude(status__in=['Delivered', 'Cancelled']).count()}
    reviews = item.reviews.count()
    # A design places it (placed_items) or lists it in its plant list (plant_breakdown)
    candidates = (GardenDesign.objects
                  .annotate(_p=Cast('placed_items', TextField()), _b=Cast('plant_breakdown', TextField()))
                  .filter(Q(_p__contains=key) | Q(_b__contains=key)).values_list('placed_items', 'plant_breakdown'))
    designs = sum(1 for placed, plants in candidates.iterator() if _mentions(placed, key) or _mentions(plants, key))
    versions = _count_json(DesignReview, 'snapshot', key)   # designs as the office reviewed them, before later changes
    qty = max(0, item.on_shelf or 0)   # what is physically there, units held for orders included
    return {
        'id': item.id, 'name': item.name, 'is_active': item.is_active,
        'orders': orders, 'reviews': reviews, 'designs': designs, 'design_versions': versions,
        'stock': {'quantity': qty, 'value': float(qty * (item.unit_price or 0))},
        'stock_moves': StockMovement.objects.filter(item=item).count(),
        'in_use': bool(orders['total'] or reviews or designs or versions),
    }


def drop_from_saved_carts(item_id):
    """A deleted item leaves every saved cart (carts hold only ids and quantities)."""
    from .models import SavedCart
    key = str(item_id)
    for cart in SavedCart.objects.annotate(_t=Cast('items', TextField())).filter(_t__contains=key):
        kept = [line for line in cart.items if not (isinstance(line, dict) and str(line.get('id')) == key)]
        if len(kept) != len(cart.items):
            SavedCart.objects.filter(pk=cart.pk).update(items=kept)
