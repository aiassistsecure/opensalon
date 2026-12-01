"""GoDaddy Tap to Pay: deferred settlement for checkout.

Why this shape: GoDaddy's Commerce API can create orders, but an
API-created order cannot be converted into a transaction — not in
the GoDaddy app, not through the API — and the Transactions API is
read-only. A charge is born only inside GoDaddy's own app flow.
So the tender runs in two phases:

1. :func:`begin_godaddy_payment` puts the ticket into an awaiting
   state: a ``PENDING`` GoDaddy ``Payment`` carrying the sale's
   exact total and its creation timestamp. The desk keys that
   amount into the GoDaddy Commerce app and takes Tap to Pay.
2. :func:`reconcile_godaddy` polls the Transactions API, matches
   each completed charge to the oldest awaiting ticket of the
   exact same amount whose pending timestamp precedes the charge
   (within the match window), and settles that ticket with the
   real GoDaddy transaction id — the same settlement tail every
   other tender uses (``checkout.sales.finalize_sale``). A ticket
   whose total is partly covered by held deposits awaits only
   the amount still due; its deposit reservations
   (:mod:`checkout.deposits`) settle in the same pass, before
   the receipt is built.

Every completed charge the API reports is written to the
``GoDaddyTransaction`` ledger exactly once, matched or not. A
charge no ticket claims stays on the ledger unallocated and
surfaces in the cashup unallocated report
(:func:`unallocated_transactions`); it is never silently dropped.

The salon's own GoDaddy credentials come from settings, which
read the environment: ``OPENSALON_GODADDY_API_TOKEN`` (a Commerce
personal access token) and ``OPENSALON_GODADDY_STORE_ID``.
``OPENSALON_GODADDY_API_BASE`` and
``OPENSALON_GODADDY_MATCH_WINDOW_MINUTES`` may override the API
base URL and the match window. Core stores no credential default
and never logs the token.
"""
import datetime
import json
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from threading import RLock

from django.conf import settings
from django.db import transaction

from .deposits import settle_deposit_applications
from .models import GoDaddyTransaction, Payment, Sale
from .payments import GoDaddyProvider
from .sales import finalize_sale

# Embedded tills and reconciliation share a process without SQL row locks.
_pending_lock = RLock()

DEFAULT_API_BASE = "https://api.godaddy.com"
DEFAULT_MATCH_WINDOW_MINUTES = 30

# Transaction types that are a charge the guest made. A CAPTURE is
# the settlement echo of an AUTHORIZE (same money, later id), so
# it is never matched itself — matching it would double-count.
CHARGE_TYPES = frozenset({"AUTHORIZE", "SALE"})
COMPLETED = "COMPLETED"


class GoDaddyNotConfigured(Exception):
    """Raised when a GoDaddy action is attempted with no credentials."""


@dataclass(frozen=True)
class GoDaddyTransactionData:
    """One transaction as the GoDaddy API reported it."""

    transaction_id: str
    type: str
    status: str
    amount: Decimal
    occurred_at: datetime.datetime
    entry_method: str = ""


@dataclass
class ReconcileReport:
    """The outcome of one reconciler pass."""

    matched: list = field(default_factory=list)  # [(Payment, GoDaddyTransaction)]
    unallocated: list = field(default_factory=list)  # [GoDaddyTransaction]


def _parse_timestamp(value):
    parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def parse_transaction(item):
    """Translate one raw Transactions API item, or return None.

    Amounts cross the boundary in cents and are stored as Decimal
    dollars. An item with no id or no amount total cannot be
    matched or reported, so it is skipped rather than guessed at.
    """
    transaction_id = item.get("transactionId")
    amount = (item.get("amount") or {}).get("total")
    if not transaction_id or amount is None:
        return None
    card = (item.get("fundingSource") or {}).get("cardDetail") or {}
    entry = (card.get("entryDetails") or {}).get("entryMethod") or ""
    return GoDaddyTransactionData(
        transaction_id=str(transaction_id),
        type=str(item.get("type") or ""),
        status=str(item.get("status") or ""),
        amount=(Decimal(int(amount)) / Decimal("100")).quantize(Decimal("0.01")),
        occurred_at=_parse_timestamp(item.get("createdAt")),
        entry_method=str(entry),
    )


class GoDaddyClient:
    """The thinnest possible reader for the Transactions API.

    Read-only by construction: the API offers no way to create a
    transaction, so this client only ever issues GETs. ``opener``
    is injectable for tests; production uses ``urllib``.
    """

    def __init__(self, token, store_id, base_url=DEFAULT_API_BASE, opener=None):
        self._token = token
        self._store_id = store_id
        self._base_url = (base_url or DEFAULT_API_BASE).rstrip("/")
        self._opener = opener or urllib.request.urlopen

    @classmethod
    def from_settings(cls):
        token = getattr(settings, "OPENSALON_GODADDY_API_TOKEN", "") or ""
        store_id = getattr(settings, "OPENSALON_GODADDY_STORE_ID", "") or ""
        if not token or not store_id:
            raise GoDaddyNotConfigured(
                "GoDaddy reconciliation is not configured. Set "
                "OPENSALON_GODADDY_API_TOKEN and "
                "OPENSALON_GODADDY_STORE_ID to the salon's own "
                "GoDaddy Commerce credentials."
            )
        return cls(
            token=token,
            store_id=store_id,
            base_url=getattr(
                settings, "OPENSALON_GODADDY_API_BASE", DEFAULT_API_BASE
            ),
        )

    def _get_json(self, url):
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
            },
            method="GET",
        )
        with self._opener(request) as response:
            return json.loads(response.read().decode("utf-8"))

    def list_transactions(self):
        """Every transaction the store reports, oldest page first.

        Follows the API's ``next`` pagination links; the page cap
        keeps a misbehaving feed from looping the reconciler.
        """
        url = (
            f"{self._base_url}/v2/commerce/stores/"
            f"{self._store_id}/transactions?pageSize=100"
        )
        found = []
        for _ in range(100):
            payload = self._get_json(url)
            for item in payload.get("items") or []:
                parsed = parse_transaction(item)
                if parsed is not None:
                    found.append(parsed)
            next_href = next(
                (
                    link.get("href")
                    for link in payload.get("links") or []
                    if link.get("rel") == "next"
                ),
                None,
            )
            if not next_href:
                break
            url = (
                next_href
                if next_href.startswith("http")
                else self._base_url + next_href
            )
        return found


def begin_godaddy_payment(sale, amount=None):
    """Put an open ``sale`` into the awaiting-GoDaddy state.

    Records a ``PENDING`` GoDaddy payment for the sale's exact
    total; the payment's creation time is the pending timestamp
    the reconciler matches against. The sale itself stays ``OPEN``
    — it settles only when the charge lands. Returns the payment.
    Raises ``ValueError`` for a sale that cannot be paid this way
    (not open, empty, non-positive total, or already awaiting a
    GoDaddy payment).

    ``amount`` overrides the charge when part of the total is
    already covered another way — a held deposit reserved against
    the sale (see :mod:`checkout.deposits`): the desk keys in
    only what is still due, the reconciler matches that exact
    amount, and the deposit applications settle alongside the
    charge in :func:`reconcile_godaddy`. The amount must be
    positive and no more than the sale's total plus its tip.
    """
    if sale is None:
        raise ValueError("a sale is required")
    if sale.status != Sale.Status.OPEN:
        raise ValueError("items and settlement need an open sale")
    if not list(sale.items.all()):
        raise ValueError("cannot start a GoDaddy payment for an empty sale")
    total = sale.total
    if total <= 0:
        raise ValueError(
            "cannot start a GoDaddy payment for a non-positive total"
        )
    if amount is None:
        amount = total
    amount = Decimal(amount)
    if amount <= 0:
        raise ValueError(
            "cannot start a GoDaddy payment for a non-positive amount"
        )
    if amount > total + sale.tip:
        raise ValueError("a GoDaddy payment cannot exceed the sale total")
    if sale.payments.filter(
        method=Payment.Method.GODADDY, status=Payment.Status.PENDING
    ).exists():
        raise ValueError("sale already has a GoDaddy payment awaiting confirmation")
    result = GoDaddyProvider().charge(amount, reference=f"sale-{sale.pk}")
    return Payment.objects.create(
        sale=sale,
        method=Payment.Method.GODADDY,
        amount=amount,
        status=result.status,
        provider_reference=result.reference or "",
    )


def switch_pending_tender(sale_id, appointment, method):
    """Settle the original ticket and its reserved balance under the new tender."""
    from .payments import CashProvider, ExternalTenderProvider

    providers = {"cash": CashProvider, "external": ExternalTenderProvider}
    if method not in providers:
        raise ValueError("Choose cash or card to switch this pending ticket.")
    with _pending_lock, transaction.atomic():
        payment = Payment.objects.select_for_update().filter(
            sale_id=sale_id, method=Payment.Method.GODADDY, status=Payment.Status.PENDING
        ).first()
        if payment is None:
            raise ValueError("This ticket is no longer awaiting GoDaddy. Check its receipt.")
        sale = payment.sale
        if (sale.status != Sale.Status.OPEN or sale.salon_id != appointment.staff_member.salon_id
                or not sale.items.filter(appointment=appointment).exists()):
            raise ValueError("This visit has no matching open ticket.")
        result = providers[method]().charge(payment.amount, reference=f"sale-{sale.pk}")
        if not result.success:
            raise ValueError("Tender failed. The ticket is still pending.")
        payment.method = method
        payment.status = result.status
        payment.provider_reference = result.reference
        payment.save(update_fields=["method", "status", "provider_reference", "updated_at"])
        settle_deposit_applications(sale)
        finalize_sale(sale)
        return sale


def _match_window():
    minutes = getattr(
        settings,
        "OPENSALON_GODADDY_MATCH_WINDOW_MINUTES",
        DEFAULT_MATCH_WINDOW_MINUTES,
    )
    return datetime.timedelta(minutes=int(minutes))


def reconcile_godaddy(salon, client=None, window=None):
    """Match the salon's reported GoDaddy charges to awaiting tickets.

    A charge settles a ticket only when it is a completed charge
    (an AUTHORIZE or SALE — never its CAPTURE echo), its amount
    equals the ticket's pending amount exactly, and it occurred
    at or after the ticket entered the awaiting state and within
    ``window`` of that moment. Charges are considered oldest
    first and awaiting tickets oldest first, so when the same
    amount is awaiting twice, the older ticket settles first and
    one charge settles exactly one ticket. Returns a
    :class:`ReconcileReport`; every completed charge seen is on
    the ledger afterwards, settled or unallocated.
    """
    if salon is None:
        raise ValueError("reconcile_godaddy needs a salon")
    if client is None:
        client = GoDaddyClient.from_settings()
    if window is None:
        window = _match_window()
    charges = sorted(
        (
            txn
            for txn in client.list_transactions()
            if txn.type in CHARGE_TYPES and txn.status == COMPLETED
        ),
        key=lambda txn: (txn.occurred_at, txn.transaction_id),
    )
    pending = list(
        Payment.objects.filter(
            sale__salon=salon,
            method=Payment.Method.GODADDY,
            status=Payment.Status.PENDING,
        ).order_by("created_at", "id")
    )
    report = ReconcileReport()
    for charge in charges:
        ledger, _created = GoDaddyTransaction.objects.get_or_create(
            salon=salon,
            transaction_id=charge.transaction_id,
            defaults={
                "amount": charge.amount,
                "status": charge.status,
                "entry_method": charge.entry_method,
                "occurred_at": charge.occurred_at,
            },
        )
        if ledger.payment_id is not None:
            continue  # settled by an earlier pass; never re-match
        match = next(
            (
                payment
                for payment in pending
                if payment.amount == charge.amount
                and payment.created_at <= charge.occurred_at
                <= payment.created_at + window
            ),
            None,
        )
        if match is None:
            report.unallocated.append(ledger)
            continue
        with _pending_lock, transaction.atomic():
            ledger = GoDaddyTransaction.objects.select_for_update().get(pk=ledger.pk)
            if ledger.payment_id is not None:
                continue
            # The desk may have switched tender since the API feed was read.
            current = Payment.objects.select_for_update().filter(
                pk=match.pk, method=Payment.Method.GODADDY, status=Payment.Status.PENDING
            ).first()
            if current is None:
                pending.remove(match)
                report.unallocated.append(ledger)
                continue
            match = current
            match.status = Payment.Status.COMPLETED
            match.provider_reference = charge.transaction_id
            match.save(update_fields=["status", "provider_reference", "updated_at"])
            ledger.payment = match
            ledger.save(update_fields=["payment"])
            # Deposits reserved against this ticket apply in the
            # same settlement, before the receipt is built, so the
            # ticket's payment story carries them alongside the
            # GoDaddy charge that settled the remainder.
            settle_deposit_applications(match.sale)
            finalize_sale(match.sale)
        pending.remove(match)
        report.matched.append((match, ledger))
    return report


def unallocated_transactions(salon, since, until):
    """GoDaddy charges in [``since``, ``until``] no ticket claimed.

    The cashup unallocated report: money the salon's GoDaddy
    account took in the period that reconciliation could not tie
    to a ticket, listed so a human can settle it by hand. It is a
    read over the ledger — running it changes nothing.
    """
    return list(
        GoDaddyTransaction.objects.filter(
            salon=salon,
            payment__isnull=True,
            occurred_at__gte=since,
            occurred_at__lte=until,
        ).order_by("occurred_at", "id")
    )
