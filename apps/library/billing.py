"""
Project billing rules: the downpayment and the balance are computed, never typed (capstone panel revision 5).

  downpayment  = contract price × PricingSettings.downpayment_percent (the rate card). It is asked for
                 automatically when the office confirms a booking (Pending → Preparing), and an unpaid link is
                 re-priced when the contract price changes (views_api.reprice_downpayment).
  balance      = what is still owed and not already in an open payment link.

Payment links (ProjectPaymentRequest) carry their kind, so the downpayment link is always recognisable.
Money is Decimal, rounded to the centavo.
"""
from decimal import ROUND_HALF_UP, Decimal

from .models import PricingSettings

CENT = Decimal('0.01')
DOWNPAYMENT, BALANCE, OTHER = 'downpayment', 'balance', 'other'
REQUEST_KINDS = (DOWNPAYMENT, BALANCE)


class BillingError(ValueError):
    """A request the rules refuse; the message is shown to the office as is."""


def _money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _pending(tracker, kind=None):
    """Open payment links (from the prefetched list when the caller prefetched it)."""
    return [r for r in tracker.payment_requests.all() if r.status == 'PENDING' and (kind is None or r.kind == kind)]


def paid(tracker):
    return tracker.total_price - tracker.remaining_balance


def downpayment_amount(tracker, ps=None):
    ps = ps or PricingSettings.current()
    return _money(tracker.total_price * ps.downpayment_percent / 100)


def downpayment_due(tracker, ps=None):
    """What is still owed of the downpayment (payments of any kind count towards it first)."""
    return max(Decimal(0), downpayment_amount(tracker, ps) - paid(tracker))


def requestable(tracker):
    """Owed and not already in an open payment link."""
    return max(Decimal(0), tracker.remaining_balance - sum((r.amount for r in _pending(tracker)), Decimal(0)))


def label_for(kind, ps=None):
    if kind == DOWNPAYMENT:
        ps = ps or PricingSettings.current()
        return f'Downpayment ({ps.downpayment_percent.normalize():f}%)'
    return 'Balance'


def amount_for(tracker, kind, ps=None):
    """The amount of a new payment link of this kind; raises BillingError when none should be sent."""
    if kind == DOWNPAYMENT:
        if downpayment_amount(tracker, ps) <= 0:
            raise BillingError('No downpayment to ask for: set the contract price, and the downpayment % in Pricing.')
        if _pending(tracker, DOWNPAYMENT):
            raise BillingError('A downpayment link is already open. Resend it, or cancel it first.')
        due = downpayment_due(tracker, ps)
        if due <= 0:
            raise BillingError('The downpayment is already paid.')
        amount = min(due, requestable(tracker))
        if amount <= 0:
            raise BillingError('The whole balance already has open payment links.')
        return amount
    if kind == BALANCE:
        amount = requestable(tracker)
        if amount <= 0:
            raise BillingError('Nothing left to ask for: the balance is paid or already has open payment links.')
        return amount
    raise BillingError('Choose the downpayment or the balance. Amounts are worked out from the contract price.')


def cash_amount_for(tracker, kind, ps=None):
    """The amount of a payment the office records as received (downpayment or the full balance)."""
    if kind == DOWNPAYMENT:
        due = min(downpayment_due(tracker, ps), tracker.remaining_balance)
        if due <= 0:
            raise BillingError('The downpayment is already paid.')
        return due
    if kind == BALANCE:
        if tracker.remaining_balance <= 0:
            raise BillingError('Nothing left to collect.')
        return tracker.remaining_balance
    raise BillingError('Choose downpayment, full balance or another amount.')


def summary(tracker, ps=None):
    """What the office's billing screen and the customer's booking card show."""
    ps = ps or PricingSettings.current()
    amount = downpayment_amount(tracker, ps)
    due = downpayment_due(tracker, ps)
    open_link = next(iter(_pending(tracker, DOWNPAYMENT)), None)
    return {
        'downpayment': {
            'percent': float(ps.downpayment_percent),
            'amount': float(amount),
            'due': float(due),
            'paid': amount > 0 and due <= 0,
            'open_request': open_link.id if open_link else None,
        },
        'balance_requestable': float(requestable(tracker)),
    }
