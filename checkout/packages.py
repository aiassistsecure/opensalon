"""Packages & memberships at the till: selling, spending, discounting.

Backend only — no views, templates, or UI.

PK-1 (``checkout.models.Package`` / ``ClientPackage`` /
``MembershipTemplate`` / ``ClientMembership``) follows the two
held-value lanes already in core:

* Selling mirrors :mod:`checkout.giftcards`: a ``package`` or
  ``membership`` line on a normal open sale, settled by the
  caller through the usual tenders (``checkout.sales.complete_sale``).
  The line kinds sit outside the service/retail/series gross
  split in :mod:`checkout.summary`, exactly as gift-card lines
  do — selling a bundle or a term is a liability, not income.
* Spending a package session mirrors
  :mod:`checkout.deposits`: the redemption row is the ledger,
  sessions remaining is computed from it (never stored), and a
  completed ``package``-tender :class:`Payment` carries the
  spend in the sale's payment story. Exactly-once is
  structural: a redemption is unique per (bundle, sale), and a
  bundle with no sessions left refuses.
* A membership discount is not a parallel path: it is a plain
  recorded ``SaleItem.discount_amount``, computed here from the
  member's live template percent and written by the caller
  through the sale's existing discount mechanism, so
  ``Sale.total`` nets it like every other discount.

All the math — sessions remaining, membership liveness, the
discount amount — lives here and on the models; views only
carry ids in and refusals out. This module names no payment
provider and moves no money anywhere else. Money is
``Decimal`` only.
"""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

from .models import (
    ClientMembership,
    ClientPackage,
    MembershipTemplate,
    Package,
    PackageRedemption,
    Payment,
    Sale,
    SaleItem,
)

_ZERO = Decimal("0.00")
_CENT = Decimal("0.01")


def _require_open(sale):
    if sale is None:
        raise ValueError("a sale is required")
    if sale.status != Sale.Status.OPEN:
        raise ValueError("packages and memberships are sold on an open sale")


def sell_package(sale, package, client):
    """Ring ``package`` up on an open ``sale`` for ``client``.

    Creates the sale's ``package`` line (price and session
    count snapshotted) and the client's held bundle. The sale
    itself is settled by the caller through the usual tenders.
    """
    _require_open(sale)
    if package is None or client is None:
        raise ValueError("sell_package needs a package and a client")
    if not package.active:
        raise ValueError(f"package {package.name} is not active")
    if package.salon_id != sale.salon_id:
        raise ValueError("package does not belong to the sale's salon")
    if client.salon_id != sale.salon_id:
        raise ValueError("client does not belong to the sale's salon")
    SaleItem.objects.create(
        sale=sale,
        kind=SaleItem.Kind.PACKAGE,
        service=package.service,
        description=(
            f"Package: {package.name} ({package.sessions} sessions)"
        ),
        quantity=1,
        unit_price=package.price,
    )
    return ClientPackage.objects.create(
        client=client,
        package=package,
        sale=sale,
        sessions_total=package.sessions,
        purchased_at=timezone.now(),
        status=ClientPackage.Status.ACTIVE,
    )


def sell_membership(sale, template, client):
    """Ring ``template`` up on an open ``sale`` for ``client``.

    Creates the sale's ``membership`` line and the client's
    held membership, its window snapshotted from the template
    (start now, end start + duration). The sale itself is
    settled by the caller through the usual tenders.
    """
    _require_open(sale)
    if template is None or client is None:
        raise ValueError("sell_membership needs a template and a client")
    if not template.active:
        raise ValueError(f"membership {template.name} is not active")
    if template.salon_id != sale.salon_id:
        raise ValueError("membership does not belong to the sale's salon")
    if client.salon_id != sale.salon_id:
        raise ValueError("client does not belong to the sale's salon")
    SaleItem.objects.create(
        sale=sale,
        kind=SaleItem.Kind.MEMBERSHIP,
        description=f"Membership: {template.name}",
        quantity=1,
        unit_price=template.price,
    )
    starts_at = timezone.now()
    return ClientMembership.objects.create(
        client=client,
        template=template,
        sale=sale,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(days=template.duration_days),
    )


def spendable_packages(client, service=None):
    """The client's bundles that can still settle a session.

    Active, with sessions remaining, oldest purchase first —
    the bundle bought earliest is spent earliest. ``service``
    narrows to bundles for that one service.
    """
    if client is None:
        return []
    bundles = (
        ClientPackage.objects.filter(
            client=client, status=ClientPackage.Status.ACTIVE
        )
        .select_related("package", "package__service")
        .order_by("purchased_at", "id")
    )
    if service is not None:
        bundles = bundles.filter(package__service=service)
    return [b for b in bundles if b.sessions_remaining() > 0]


def package_refusal(bundle, client=None, service=None):
    """Why ``bundle`` cannot settle a session, or None when it can."""
    if bundle is None:
        return "no such package for this client"
    if client is not None and bundle.client_id != client.pk:
        return "package belongs to a different client"
    if service is not None and bundle.package.service_id != service.pk:
        return "package is for a different service"
    if bundle.status != ClientPackage.Status.ACTIVE:
        return f"package is {bundle.status}"
    if bundle.sessions_remaining() <= 0:
        return "package has no sessions left"
    return None


def apply_package_session(sale, bundle, amount, appointment=None):
    """Spend one session of ``bundle`` against ``sale``.

    ``amount`` is the service line the session settles, in
    full. Writes the redemption (the ledger row) and a
    completed ``package``-tender payment carrying it in the
    sale's payment story, then refreshes the bundle's derived
    status. Raises ``ValueError`` — writing nothing — when the
    bundle cannot spend, or when it has already settled this
    sale (exactly-once).
    """
    refusal = package_refusal(bundle)
    if refusal:
        raise ValueError(refusal)
    if bundle.package.salon_id != sale.salon_id:
        raise ValueError("package does not belong to the sale's salon")
    if sale.client_id is not None and bundle.client_id != sale.client_id:
        raise ValueError("package belongs to a different client")
    if PackageRedemption.objects.filter(
        client_package=bundle, sale=sale
    ).exists():
        raise ValueError("package already settled this sale")
    amount = Decimal(amount)
    if amount <= 0:
        raise ValueError("a package session settles a positive amount")
    payment = Payment.objects.create(
        sale=sale,
        method=Payment.Method.PACKAGE,
        amount=amount,
        status=Payment.Status.COMPLETED,
        provider_reference=f"package:{bundle.pk}",
    )
    redemption = PackageRedemption.objects.create(
        client_package=bundle,
        sale=sale,
        appointment=appointment,
        payment=payment,
    )
    bundle.refresh_status()
    return redemption


def package_amount_for_sale(sale):
    """Package tender total recorded against ``sale``."""
    return sum(
        (
            payment.amount
            for payment in sale.payments.filter(
                method=Payment.Method.PACKAGE,
                status=Payment.Status.COMPLETED,
            )
        ),
        _ZERO,
    )


def active_memberships(client, at=None):
    """The client's memberships live at ``at`` (default now)."""
    if client is None:
        return []
    return [
        membership
        for membership in ClientMembership.objects.filter(client=client)
        .select_related("template")
        .order_by("-starts_at", "-id")
        if membership.is_active(at)
    ]


def membership_discount(client, service, line_amount, at=None):
    """(membership, discount) for one service line, or (None, 0).

    The best live percent among the client's memberships whose
    template covers ``service``, applied to ``line_amount``
    through the sale's ordinary recorded-discount math — the
    caller writes the returned amount as the line's
    ``discount_amount``; nothing here invents a second path.
    """
    line_amount = Decimal(line_amount)
    best, best_percent = None, Decimal("0")
    for membership in active_memberships(client, at):
        percent = membership.discount_for(service, at)
        if percent > best_percent:
            best, best_percent = membership, percent
    if best is None or line_amount <= 0:
        return None, _ZERO
    discount = (line_amount * best_percent / Decimal("100")).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    return best, min(discount, line_amount)
