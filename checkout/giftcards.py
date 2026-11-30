"""Gift cards at the till: selling, redeeming, and the liability.

Backend only — no views, templates, or UI.

GC-1 (``checkout.models.GiftCard``) is the ledger: a card's
balance is computed from its transactions, never stored. This
module is the till's one door onto that ledger, mirroring
:mod:`checkout.deposits` — value the salon already holds, spent
as its own tender:

* :func:`sell_gift_card` rings a card up on an open sale: a
  ``gift_card`` line item carries the amount (so the sale's
  total is the amount to settle for the card, exactly like any
  other line), the card is created ``active``, and an ``issue``
  transaction links the card to the sale. The caller settles
  the sale through the usual tender routes
  (``checkout.sales.complete_sale``) — how the purchaser paid
  is that sale's tender story, never the card's.
* :func:`lookup_card` finds a card by code, scoped to the
  salon — a code from another salon is simply not found, so a
  foreign card can never be spent here.
* :func:`apply_gift_card` spends a card against a sale: the
  redemption is capped at what is still due, ``GiftCard.redeem``
  writes the ledger row linked to the sale, and a completed
  ``gift_card``-tender :class:`Payment` puts the spend in the
  sale's payment story (receipt tender snapshot, cashup and
  tender totals) as its own tender line — the card's money,
  never folded into the day's cash or card.
* :func:`outstanding_liability` is the Insights figure: the
  sum of ``balance()`` over the salon's active cards, computed
  from the ledger every time — no stored counter can drift.

A gift card is the salon's own liability, settled only through
its ledger: this module names no payment provider and moves
no money anywhere else. Money is ``Decimal`` only.
"""
import uuid
from decimal import Decimal, InvalidOperation

from .models import GiftCard, GiftCardTransaction, Payment, Sale, SaleItem

_ZERO = Decimal("0.00")
_CENT = Decimal("0.01")


def _money(value, label):
    if isinstance(value, (bool, float)):
        raise ValueError(f"{label} must be a Decimal amount")
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{label} must be a Decimal amount") from None
    if amount <= 0:
        raise ValueError(f"{label} must be positive")
    return amount.quantize(_CENT)


def generate_code(salon):
    """A fresh card code for ``salon``, unique within the salon.

    The shape follows the ledger's own examples (``GC-`` plus a
    short random tail, the payments lane's uuid-hex pattern);
    the per-salon unique constraint is the law, so a collision
    simply draws again.
    """
    while True:
        code = f"GC-{uuid.uuid4().hex[:8].upper()}"
        if not GiftCard.objects.filter(salon=salon, code=code).exists():
            return code


def sell_gift_card(sale, amount, recipient_name="", purchaser=None,
                   code=None):
    """Ring a gift card up on an open ``sale``; return the card.

    Creates the sale's ``gift_card`` line, the ``active`` card,
    and its ``issue`` ledger row linked to the sale. The sale
    itself is settled by the caller through the usual tenders.
    """
    if sale.status != sale.Status.OPEN:
        raise ValueError("gift cards are sold on an open sale")
    amount = _money(amount, "gift card amount")
    if purchaser is not None and purchaser.salon_id != sale.salon_id:
        raise ValueError("purchaser does not belong to the sale's salon")
    code = (code or "").strip().upper() or generate_code(sale.salon)
    card = GiftCard.objects.create(
        salon=sale.salon,
        code=code,
        initial_amount=amount,
        purchaser=purchaser,
        recipient_name=(recipient_name or "").strip(),
    )
    SaleItem.objects.create(
        sale=sale,
        kind=SaleItem.Kind.GIFT_CARD,
        description=f"Gift card {card.code}",
        quantity=1,
        unit_price=amount,
    )
    card.transactions.create(
        kind=GiftCardTransaction.Kind.ISSUE,
        amount=amount,
        sale=sale,
        note="Sold at the till",
    )
    return card


def lookup_card(salon, code):
    """(card, error) for ``code`` at ``salon`` — the till's lookup.

    The card is returned whenever the code is this salon's,
    whatever its state, so the desk can see a balance or a
    status; ``error`` is the clean refusal for a code this
    salon never issued.
    """
    code = (code or "").strip().upper()
    if not code:
        return None, "no gift card code given"
    card = (
        GiftCard.objects.filter(salon=salon, code__iexact=code).first()
    )
    if card is None:
        return None, f"no gift card with code {code}"
    return card, None


def card_refusal(card, code=""):
    """Why ``card`` cannot be spent, or None when it can."""
    if card is None:
        return f"no gift card with code {(code or '').strip().upper()}"
    if card.status != GiftCard.Status.ACTIVE:
        return f"gift card {card.code} is not active"
    if card.balance() <= 0:
        return f"gift card {card.code} has no balance left"
    return None


def apply_gift_card(sale, card, amount_due):
    """Spend ``card`` against ``sale``; return the amount applied.

    The spend is capped at ``amount_due`` and at the card's
    balance, so a card never over-tenders a sale. ``redeem``
    writes the ledger row (and flips a fully spent card to
    ``redeemed``); the completed ``gift_card`` payment records
    the tender on the sale.
    """
    refusal = card_refusal(card)
    if refusal:
        raise ValueError(refusal)
    if card.salon_id != sale.salon_id:
        raise ValueError("gift card does not belong to the sale's salon")
    applied = min(_money(amount_due, "amount due"), card.balance())
    card.redeem(applied, sale=sale, note=f"Sale #{sale.pk}")
    Payment.objects.create(
        sale=sale,
        method=Payment.Method.GIFT_CARD,
        amount=applied,
        status=Payment.Status.COMPLETED,
        provider_reference=card.code,
    )
    return applied


def gift_card_amount_for_sale(sale):
    """Gift-card tender total recorded against ``sale``."""
    return sum(
        (
            payment.amount
            for payment in sale.payments.filter(
                method=Payment.Method.GIFT_CARD,
                status=Payment.Status.COMPLETED,
            )
        ),
        _ZERO,
    )


def outstanding_liability(salon):
    """What the salon owes its gift-card holders right now.

    The sum of ``balance()`` over the salon's active cards —
    computed from the ledger on every call, never stored.
    """
    return sum(
        (card.balance() for card in salon.gift_cards.filter(
            status=GiftCard.Status.ACTIVE
        )),
        _ZERO,
    )
