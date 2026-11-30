"""Read-only standalone exports for packages & memberships (PK-1).

Backend only — no views, templates, or UI. Read-only: these
services never create, edit, or delete a record; they only
read stored rows back.

Founding rule (Exit Principle): anything a salon can enter, it
can fully export. The salon_data bundle carries these five
sections for restore; this module is their per-record
standalone counterpart, one function per section, each
returning a plain JSON-serializable list of dicts plus a CSV
string built from that same list, so the two formats can never
disagree — one source of truth.

Rows carry the model's own fields, verbatim: money as a string
to two decimal places (``Decimal`` is not JSON-serializable
and no money value ever passes through a float), timestamps
as ISO-8601 strings, booleans as booleans. ``salon_id`` is
read through the owning record (a client bundle's salon is
its package's salon; a redemption's is its bundle's), never
invented. A template's chosen services export as
``service_ids`` — the bundle additionally carries the
parallel ``service_external_ids`` link column, which is
restore data, not a second fact.
"""
import csv
import io
from decimal import Decimal

from .models import (
    ClientMembership,
    ClientPackage,
    MembershipTemplate,
    Package,
    PackageRedemption,
)

_CENTS = Decimal("0.01")

PACKAGE_FIELDNAMES = [
    "id", "salon_id", "name", "service_id", "sessions", "price",
    "active",
]
CLIENT_PACKAGE_FIELDNAMES = [
    "id", "salon_id", "client_id", "package_id", "sale_id",
    "sessions_total", "purchased_at", "status",
]
PACKAGE_REDEMPTION_FIELDNAMES = [
    "id", "salon_id", "client_package_id", "sale_id",
    "appointment_id", "redeemed_at",
]
MEMBERSHIP_TEMPLATE_FIELDNAMES = [
    "id", "salon_id", "name", "price", "duration_days",
    "discount_percent", "service_ids", "active",
]
CLIENT_MEMBERSHIP_FIELDNAMES = [
    "id", "salon_id", "client_id", "template_id", "sale_id",
    "starts_at", "ends_at", "cancelled",
]


def _money(value):
    return str(Decimal(value).quantize(_CENTS))


def _dt(value):
    return value.isoformat() if value is not None else None


def _salon_id(salon):
    if salon is None:
        return None
    salon_id = getattr(salon, "pk", salon)
    return salon_id


def _to_csv(rows, fieldnames):
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                key: (
                    ",".join(str(v) for v in row[key])
                    if isinstance(row.get(key), list)
                    else row.get(key)
                )
                for key in fieldnames
            }
        )
    return buffer.getvalue()


def export_packages(salon):
    """``salon``'s package definitions as a list of dicts."""
    salon_id = _salon_id(salon)
    if salon_id is None:
        return []
    return [
        {
            "id": package.pk,
            "salon_id": package.salon_id,
            "name": package.name,
            "service_id": package.service_id,
            "sessions": package.sessions,
            "price": _money(package.price),
            "active": package.active,
        }
        for package in Package.objects.filter(salon_id=salon_id)
    ]


def export_packages_csv(salon):
    return _to_csv(export_packages(salon), PACKAGE_FIELDNAMES)


def export_client_packages(salon):
    """``salon``'s client-held package bundles as dicts."""
    salon_id = _salon_id(salon)
    if salon_id is None:
        return []
    return [
        {
            "id": bundle.pk,
            "salon_id": bundle.package.salon_id,
            "client_id": bundle.client_id,
            "package_id": bundle.package_id,
            "sale_id": bundle.sale_id,
            "sessions_total": bundle.sessions_total,
            "purchased_at": _dt(bundle.purchased_at),
            "status": bundle.status,
        }
        for bundle in ClientPackage.objects.filter(
            package__salon_id=salon_id
        ).select_related("package")
    ]


def export_client_packages_csv(salon):
    return _to_csv(
        export_client_packages(salon), CLIENT_PACKAGE_FIELDNAMES)


def export_package_redemptions(salon):
    """``salon``'s package session redemptions as dicts."""
    salon_id = _salon_id(salon)
    if salon_id is None:
        return []
    return [
        {
            "id": redemption.pk,
            "salon_id": redemption.client_package.package.salon_id,
            "client_package_id": redemption.client_package_id,
            "sale_id": redemption.sale_id,
            "appointment_id": redemption.appointment_id,
            "redeemed_at": _dt(redemption.redeemed_at),
        }
        for redemption in PackageRedemption.objects.filter(
            client_package__package__salon_id=salon_id
        ).select_related("client_package__package")
    ]


def export_package_redemptions_csv(salon):
    return _to_csv(
        export_package_redemptions(salon),
        PACKAGE_REDEMPTION_FIELDNAMES,
    )


def export_membership_templates(salon):
    """``salon``'s membership definitions as dicts."""
    salon_id = _salon_id(salon)
    if salon_id is None:
        return []
    return [
        {
            "id": template.pk,
            "salon_id": template.salon_id,
            "name": template.name,
            "price": _money(template.price),
            "duration_days": template.duration_days,
            "discount_percent": _money(template.discount_percent),
            "service_ids": [s.pk for s in template.services.all()],
            "active": template.active,
        }
        for template in MembershipTemplate.objects.filter(
            salon_id=salon_id
        ).prefetch_related("services")
    ]


def export_membership_templates_csv(salon):
    return _to_csv(
        export_membership_templates(salon),
        MEMBERSHIP_TEMPLATE_FIELDNAMES,
    )


def export_client_memberships(salon):
    """``salon``'s client-held memberships as dicts."""
    salon_id = _salon_id(salon)
    if salon_id is None:
        return []
    return [
        {
            "id": membership.pk,
            "salon_id": membership.template.salon_id,
            "client_id": membership.client_id,
            "template_id": membership.template_id,
            "sale_id": membership.sale_id,
            "starts_at": _dt(membership.starts_at),
            "ends_at": _dt(membership.ends_at),
            "cancelled": membership.cancelled,
        }
        for membership in ClientMembership.objects.filter(
            template__salon_id=salon_id
        ).select_related("template")
    ]


def export_client_memberships_csv(salon):
    return _to_csv(
        export_client_memberships(salon),
        CLIENT_MEMBERSHIP_FIELDNAMES,
    )
