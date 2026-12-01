"""Client Memory card (CM-1): one read-only view per client.

Aggregates only existing records — no new models, no salon-entered
data, so no salon_data export/import section is needed:

* formula history — the client's appointment/service history
  (date, service, category, stylist, status, appointment notes),
  derived from ``bookings.Appointment`` rows for that client only;
* retail history — product lines from that client's settled
  (completed) sales, via ``checkout.SaleItem`` with kind=product;
* record notes — persistent ``clients.ClientNote`` rows.
"""
from decimal import Decimal

from django.shortcuts import get_object_or_404, render

from bookings.models import Appointment
from checkout.models import Sale, SaleItem
from clients.models import Client


def build_client_memory(client):
    appointments = (
        Appointment.objects.filter(client=client)
        .select_related("service", "service__category", "staff_member")
        .prefetch_related("notes")
        .order_by("-start", "-id")
    )
    formula_history = []
    for appt in appointments:
        service_name = (
            appt.service.name if appt.service else appt.service_name
        ) or "Unknown service"
        formula_history.append({
            "appointment": appt,
            "date": appt.start,
            "service_name": service_name,
            "category_name": (
                appt.service.category.name
                if appt.service and appt.service.category else ""
            ),
            "staff_name": (
                appt.staff_member.display_name if appt.staff_member else ""
            ),
            "status": appt.status,
            "status_label": appt.get_status_display(),
            "notes": [n.body for n in appt.notes.all()],
        })

    retail_items = (
        SaleItem.objects.filter(
            sale__client=client,
            sale__status=Sale.Status.COMPLETED,
            kind=SaleItem.Kind.PRODUCT,
        )
        .select_related("sale", "product")
        .order_by("-sale__created_at", "id")
    )
    retail_history = []
    retail_total = Decimal("0.00")
    retail_units = 0
    for item in retail_items:
        retail_total += item.line_total
        retail_units += item.quantity
        retail_history.append({
            "item": item,
            "date": item.sale.completed_at or item.sale.created_at,
            "product_name": (
                item.product.name if item.product else item.description
            ) or item.description or "Product",
            "quantity": item.quantity,
            "unit_price": item.unit_price,
            "line_total": item.line_total,
        })

    notes = list(client.notes.all().order_by("-created_at", "-id"))
    return {
        "client": client,
        "formula_history": formula_history,
        "retail_history": retail_history,
        "retail_total": retail_total,
        "retail_units": retail_units,
        "retail_count": len(retail_history),
        "notes": notes,
    }


def client_memory(request, client_id):
    client = get_object_or_404(Client, pk=client_id)
    context = build_client_memory(client)
    context["nav_key"] = "clients"
    return render(request, "webui/client_memory.html", context)
