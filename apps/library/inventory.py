"""
Stock changes — one place, so every change is recorded (StockMovement) and none can overwrite another.

Staff never type a new stock number over the old one (an order placed while the edit form was open
used to be silently undone). They record what happened instead:
  restock  +N   a delivery arrived
  damaged  −N   plants died, items broke or went missing
  count    =N   a stock count found N on hand (the difference is recorded)
Orders record their own movements: sale (checkout) and released (cancelled or expired order).
Every change runs under a row lock on the item.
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


def record(item, change, reason, user=None, note=''):
    """Log a change that was already applied to `item` (its stock_quantity is the new total)."""
    StockMovement.objects.create(item=item, change=change, quantity_after=item.stock_quantity,
                                 reason=reason, user=user, note=note[:200])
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
                raise StockError(f'Only {item.stock_quantity} in stock: you can remove at most that many.')
            change = -quantity
        else:   # count: the number actually on hand
            change = quantity - item.stock_quantity
            if change == 0:
                raise StockError(f'Stock is already {quantity}. Nothing to change.')
        InventoryItem.objects.filter(pk=item.pk).update(stock_quantity=F('stock_quantity') + change)
        item.refresh_from_db(fields=['stock_quantity'])
        movement = StockMovement.objects.create(item=item, change=change, quantity_after=item.stock_quantity,
                                                reason=reason, user=user, note=str(note or '').strip()[:200])
        warn_if_low(item, change)
    return movement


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
    qty = max(0, item.stock_quantity or 0)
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
