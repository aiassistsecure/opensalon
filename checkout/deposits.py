"""Held deposits: money taken before the visit, applied at checkout.

Backend only — no views, templates, or UI.

A :class:`checkout.models.Deposit` is money the salon already
holds toward an appointment (taken at online booking, or imported
from the salon's previous system by ``import_deposits``). This
module is the one place that spends it:

* :func:`held_deposits` / :func:`held_total` — what a visit still
  has on file: deposits against any of the visit's appointments
  with value neither settled nor reserved by another open sale.
* :func:`reserve_deposits` — speak for deposits on an open sale
  whose settlement is deferred (a GoDaddy ticket awaiting its
  charge): pending :class:`DepositApplication` rows, so no second
  checkout can promise the same money.
* :func:`settle_deposit_applications` — apply a sale's pending
  reservations for real: one completed ``deposit``-tender
  :class:`Payment` per application, so the deposit rides in the
  sale's payment story (receipt tender snapshot, cashup and
  tender totals) as its own tender line — money already taken,
  never folded into the day's cash or card.
* :func:`apply_deposits` — reserve and settle in one step, for
  tenders that settle immediately (cash, external tender, and a
  visit the deposits cover in full).

Exactly-once is structural, not hoped for: a deposit's available
amount is computed from its applications, a reservation removes
its amount from availability the moment it is written, and a
settled application can never be written again against value
that is no longer there. Money is ``Decimal`` only.
"""
from collections import defaultdict
from decimal import Decimal

from .models import Deposit, DepositApplication, Payment, Sale

_ZERO = Decimal("0.00")


def held_deposits(appointments):
    """Deposits with value still available against ``appointments``.

    Oldest purchase first — the money taken earliest is spent
    earliest. A deposit counts once even when several of the
    given appointments are its own (it hangs off exactly one).
    """
    appointments = list(appointments)
    if not appointments:
        return []
    deposits = (
        Deposit.objects.filter(
            appointment__in=appointments, status=Deposit.Status.HELD
        )
        .select_related("appointment", "client")
        .order_by("purchased_at", "id")
    )
    return [d for d in deposits if d.available_amount() > 0]


def held_total(appointments):
    """Total still available against ``appointments`` (Decimal)."""
    return sum(
        (d.available_amount() for d in held_deposits(appointments)),
        _ZERO,
    )


def available_by_appointment(appointments):
    """Map appointment id -> available deposit amount, one pass.

    For read surfaces (the day book's cards) that need each
    appointment's on-file figure without a query per appointment.
    Only appointments holding value appear.
    """
    deposits = list(
        Deposit.objects.filter(
            appointment__in=appointments, status=Deposit.Status.HELD
        ).order_by().values_list("pk", "appointment_id", "amount")
    )
    if not deposits:
        return {}

    applications = list(
        DepositApplication.objects.filter(
            deposit_id__in=[deposit_id for deposit_id, _, _ in deposits]
        ).order_by().values_list("deposit_id", "amount", "status", "sale_id")
    )
    pending_sale_ids = {
        sale_id for _, _, status, sale_id in applications
        if status == DepositApplication.Status.PENDING and sale_id is not None
    }
    # Read only the sales linked to pending applications. Joining Sales
    # into the ledger query is slower on a history-sized NEDB store.
    open_sale_ids = set(
        Sale.objects.filter(pk__in=pending_sale_ids, status=Sale.Status.OPEN)
        .order_by().values_list("pk", flat=True)
    )
    applied_by_deposit = defaultdict(lambda: _ZERO)
    for deposit_id, amount, status, sale_id in applications:
        if status == DepositApplication.Status.COMPLETED or (
            status == DepositApplication.Status.PENDING and sale_id in open_sale_ids
        ):
            applied_by_deposit[deposit_id] += amount

    available = defaultdict(lambda: _ZERO)
    for deposit_id, appointment_id, amount in deposits:
        remaining = amount - applied_by_deposit[deposit_id]
        if remaining > 0:
            available[appointment_id] += remaining
    return dict(available)


def deposit_amounts_for_sale(sale):
    """(applied, reserved) deposit totals recorded against ``sale``.

    ``applied`` is what completed deposit-tender payments settled;
    ``reserved`` is what pending applications still hold for a
    sale awaiting settlement. Both zero for a sale no deposit
    ever touched.
    """
    applied = sum(
        (
            payment.amount
            for payment in sale.payments.filter(
                method=Payment.Method.DEPOSIT,
                status=Payment.Status.COMPLETED,
            )
        ),
        _ZERO,
    )
    reserved = sum(
        (
            application.amount
            for application in sale.deposit_applications.filter(
                status=DepositApplication.Status.PENDING
            )
        ),
        _ZERO,
    )
    return applied, reserved


def _plan(appointments, limit):
    """(deposit, amount) pairs covering up to ``limit``, oldest first."""
    plan = []
    remaining = Decimal(limit)
    for deposit in held_deposits(appointments):
        if remaining <= 0:
            break
        take = min(deposit.available_amount(), remaining)
        if take > 0:
            plan.append((deposit, take))
            remaining -= take
    return plan


def reserve_deposits(sale, appointments, limit):
    """Reserve held deposits against an open ``sale`` up to ``limit``.

    Writes pending applications and returns the total reserved.
    The money is not applied yet — no payment exists — but it is
    spoken for: the deposits' available amounts drop by the
    reserved sums until the sale settles (applications complete)
    or the sale goes away (reservations release). Raises
    ``ValueError`` for a sale that is not open.
    """
    if sale is None:
        raise ValueError("a sale is required")
    if sale.status != Sale.Status.OPEN:
        raise ValueError("deposits can only be reserved on an open sale")
    total = _ZERO
    for deposit, take in _plan(appointments, limit):
        DepositApplication.objects.create(
            deposit=deposit,
            sale=sale,
            amount=take,
            status=DepositApplication.Status.PENDING,
        )
        total += take
    return total


def settle_deposit_applications(sale):
    """Apply ``sale``'s pending deposit reservations; return the total.

    Each pending application completes with its own completed
    ``deposit``-tender payment, whose reference names the deposit
    it spent (``deposit:<external reference>`` when the deposit
    carries one). Call this inside the settlement transaction,
    before the sale's receipt is built, so the receipt's tender
    snapshot carries the deposit lines. A sale with no pending
    applications settles zero and writes nothing.
    """
    total = _ZERO
    pending = list(
        sale.deposit_applications.filter(
            status=DepositApplication.Status.PENDING
        )
        .select_related("deposit")
        .order_by("id")
    )
    for application in pending:
        deposit = application.deposit
        reference = (
            f"deposit:{deposit.external_reference}"
            if deposit.external_reference
            else f"deposit:{deposit.pk}"
        )
        payment = Payment.objects.create(
            sale=sale,
            method=Payment.Method.DEPOSIT,
            amount=application.amount,
            status=Payment.Status.COMPLETED,
            provider_reference=reference,
        )
        application.payment = payment
        application.status = DepositApplication.Status.COMPLETED
        application.save(update_fields=["payment", "status"])
        deposit.refresh_status()
        total += application.amount
    return total


def apply_deposits(sale, appointments, limit):
    """Apply held deposits to ``sale`` now, up to ``limit``.

    The immediate-tender path: reserve against the (still open)
    sale and settle in the same step, so the applications are
    born and completed together with their payments. Returns the
    total applied — never more than the deposits available,
    never more than ``limit``.
    """
    reserve_deposits(sale, appointments, limit)
    return settle_deposit_applications(sale)
