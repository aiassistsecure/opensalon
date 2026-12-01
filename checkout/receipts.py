"""Receipt issuing and emailing for checkout.

A receipt is a snapshot: :func:`build_receipt` copies the sale's
lines, total and tender at issue time into a ``Receipt`` so later
edits never rewrite what the client was given.

Email goes through Django's standard mail settings only
(``django.core.mail``): a salon points ``EMAIL_HOST`` /
``EMAIL_PORT`` / ``EMAIL_HOST_USER`` / ``EMAIL_HOST_PASSWORD`` /
``EMAIL_USE_TLS`` and ``DEFAULT_FROM_EMAIL`` at its own mail server
(for example its own SMTP server) in settings/environment. Core
uses no vendor email API and no payment-provider SDK or field.
"""
from decimal import Decimal, InvalidOperation

from django.core.mail import send_mail
from django.utils import timezone

from .models import Receipt


def receipt_discount_total(receipt):
    """The discount taken on this receipt's sale, from the snapshot.

    The snapshot's own arithmetic is the source: gross (each
    line's ``unit_price * quantity``) less the receipt total is
    exactly ``Sale.discount_total`` for the sale as issued —
    per-line discounts plus the whole-sale discount — with no
    new field stored anywhere.
    """
    try:
        gross = sum(
            (
                Decimal(line["unit_price"]) * int(line["quantity"])
                for line in receipt.lines
            ),
            Decimal("0.00"),
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        sale = getattr(receipt, "sale", None)
        return sale.discount_total if sale is not None else Decimal("0.00")
    return gross - Decimal(receipt.total)


def build_receipt(sale):
    """Create (or return the existing) receipt snapshot for ``sale``."""
    receipt, _created = Receipt.objects.get_or_create(
        sale=sale,
        defaults={
            "salon_name": str(sale.salon) if sale.salon_id else "",
            "lines": [
                {
                    "description": item.description or item.get_kind_display(),
                    "kind": item.kind,
                    "quantity": item.quantity,
                    "unit_price": str(item.unit_price),
                    "discount_amount": str(
                        item.discount_amount or Decimal("0.00")
                    ),
                    "line_total": str(item.line_total),
                }
                for item in sale.items.all()
            ],
            "total": sale.total,
            "tip_amount": sale.tip,
            "tender": [
                {
                    "method": payment.method,
                    "amount": str(payment.amount),
                    "status": payment.status,
                }
                for payment in sale.payments.all()
            ],
        },
    )
    return receipt


def render_receipt_text(receipt):
    """Plain-text receipt body (also used as the email body)."""
    lines = [receipt.salon_name or "Receipt", f"Sale #{receipt.sale_id}", ""]
    for line in receipt.lines:
        lines.append(
            f"{line['description']} x{line['quantity']} — {line['line_total']}"
        )
    lines.append("")
    discount_total = receipt_discount_total(receipt)
    if discount_total > 0:
        lines.append(f"Discount: -{discount_total}")
    lines.append(f"Total: {receipt.total}")
    # Receipts issued before the tip field existed read back
    # None on schemaless NEDB — a missing tip is no tip.
    tip = receipt.tip_amount or Decimal("0.00")
    if tip > 0:
        lines.append(f"Tip: {tip}")
    for tender in receipt.tender:
        lines.append(f"Paid ({tender['method']}): {tender['amount']}")
    lines.append("")
    lines.append("Thank you.")
    return "\n".join(lines)


def send_receipt(receipt, recipient=None):
    """Email ``receipt`` via Django mail; returns the receipt.

    Recipient defaults to the sale's client email. Raises ValueError
    when no recipient is available. On success records
    ``recipient_email`` and ``sent_at`` on the receipt.
    """
    sale = receipt.sale
    recipient = recipient or (sale.client.email if sale.client_id else "")
    if not recipient:
        raise ValueError("no recipient email for receipt")
    sent = send_mail(
        subject=f"Your receipt from {receipt.salon_name or 'your salon'}",
        message=render_receipt_text(receipt),
        from_email=None,  # Django uses DEFAULT_FROM_EMAIL
        recipient_list=[recipient],
    )
    if sent:
        receipt.recipient_email = recipient
        receipt.sent_at = timezone.now()
        receipt.save(update_fields=["recipient_email", "sent_at"])
    return receipt
