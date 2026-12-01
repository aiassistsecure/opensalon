"""Service-recovery context service (SR-1).

Pure service module — no views, no UI. Given an appointment, this
returns the recovery context the desk / stylist view shows for a
corrective (redo) visit: the original appointment it corrects, that
original appointment's own appointment-only notes, and what the
guest was promised (``Appointment.recovery_promise``).

Non-corrective appointments have no recovery context: the original
is ``None``, the notes list is empty, and the promise is empty —
even if stray text sits in ``recovery_promise``, it is only a
promise in the context of a corrective link.
"""
from bookings.notes import list_notes

__all__ = ["recovery_context"]


def recovery_context(appointment):
    """Return the service-recovery context for ``appointment``.

    Returns a dict with exactly these keys:

    - ``is_recovery``: True when ``appointment`` corrects another.
    - ``original``: the original ``Appointment``, or ``None``.
    - ``original_notes``: list of the original's appointment-only
      notes, newest first (``bookings.notes.list_notes``); ``[]``
      for non-corrective appointments.
    - ``recovery_promise``: the stored promise for a corrective
      visit; ``""`` for non-corrective appointments.
    """
    if appointment is None or appointment.corrective_of_id is None:
        return {
            "is_recovery": False,
            "original": None,
            "original_notes": [],
            "recovery_promise": "",
        }
    original = appointment.corrective_of
    return {
        "is_recovery": True,
        "original": original,
        "original_notes": list(list_notes(original)),
        "recovery_promise": appointment.recovery_promise or "",
    }
