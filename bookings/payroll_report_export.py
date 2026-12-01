"""Goal-gated payroll report dict/CSV export.

Backend only, read-only. Built ON TOP of
:mod:`bookings.payroll_report` — goals, revenue, minutes and
pay are that service's alone; this module never recomputes
them. One row per staff member in the service's ``by_staff``,
with the stylist's effective rates (their own override, else
the salon's) on every row so a single row stands alone.
``tips`` is the stylist's pass-through tip total for the
period and ``total_due`` is pay plus tips. ``goal_met`` renders as ``yes`` / ``no`` and is
blank when the stylist had no tracked days (goal not
measurable); ``flags`` are joined with ``;``. Empty
salon/range = header alone. Lines end "\\n".
"""
import csv
import io

from bookings.payroll_report import payroll_report

__all__ = [
    "PAYROLL_REPORT_EXPORT_FIELDNAMES",
    "export_payroll_report_csv",
    "payroll_report_csv",
    "payroll_report_rows",
]

PAYROLL_REPORT_EXPORT_FIELDNAMES = [
    "salon_id", "start_date", "end_date", "staff_member_id", "staff_name",
    "daily_service_goal", "days_worked", "period_goal", "service_revenue",
    "goal_met", "basis", "actual_minutes", "unpaid_break_minutes",
    "paid_work_minutes", "paid_hours", "commission_rate",
    "fallback_hourly_rate", "pay_amount", "tips", "total_due", "flags",
]


def payroll_report_rows(salon, start_date, end_date=None, *, staff_member=None):
    """Return per-staff payroll report rows as plain dicts."""
    report = payroll_report(salon, start_date, end_date, staff_member=staff_member)
    return _report_rows(report)


def _report_rows(report):
    if report.unresolved_lines:
        raise ValueError("Assign unmatched service lines before exporting payroll.")
    salon = report.salon
    scope = {
        "salon_id": salon.pk if salon is not None else None,
        "start_date": report.start_date.isoformat() if report.start_date else None,
        "end_date": report.end_date.isoformat() if report.end_date else None,
        "commission_rate": str(report.commission_rate),
        "fallback_hourly_rate": str(report.fallback_hourly_rate),
    }
    rows = []
    for row in report.by_staff:
        data = row.as_dict()
        data["goal_met"] = (
            "" if row.goal_met is None else ("yes" if row.goal_met else "no"))
        data["flags"] = ";".join(row.flags)
        rows.append({**scope, **data})
    return rows


def export_payroll_report_csv(salon, start_date, end_date=None, *, staff_member=None):
    """Return the per-staff payroll report for ``salon`` as a CSV string."""
    report = payroll_report(salon, start_date, end_date, staff_member=staff_member)
    return csv_from_report(report)


def csv_from_report(report):
    rows = _report_rows(report)
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=PAYROLL_REPORT_EXPORT_FIELDNAMES, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({
            name: ("" if row[name] is None else row[name])
            for name in PAYROLL_REPORT_EXPORT_FIELDNAMES
        })
    return buffer.getvalue()


payroll_report_csv = export_payroll_report_csv
