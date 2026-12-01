"""AI front desk interface seams (AFD-1, ADR 0008).

SPEC + SEAMS ONLY. No agent lives here, no network call is made,
no vendor is named, and no credentials are read. A hosted agent
outside core talks to a salon only through this module, via an
adapter written against :class:`FrontDeskAgent`;
:class:`LocalFrontDesk` is the in-core implementation.

Every operation delegates to the SAME services the guest online
booking door already uses — nothing is re-implemented in parallel:

* availability -> ``onlinebooking.services.bookable_slots``
  (-> shared ``bookings.availability``),
* booking -> ``onlinebooking.services.create_online_booking``
  (-> ``bookings.lifecycle.create_appointment(online=True)``;
  a hold is such a booking, its deposit obligation the existing
  appointment record — there is no second reservation store),
* branding -> ``onlinebooking.branding.salon_branding`` (the desk
  is branded by the salon, never by any platform or agent).

Safety shape (ADR 0008):

* Kill switch: :class:`FrontDeskPolicy` defaults to disabled.
  While disabled every operation except ``handoff`` raises
  :class:`FrontDeskDisabled`. The seam is stateless, so disabling
  takes effect on the next call.
* Consent: guest messaging is permitted only on a channel the
  client opted in to on the client record (``sms_opt_in`` /
  ``email_opt_in`` — the one source of truth, read never copied).
  The seam sends nothing itself; it only answers the check.
* Handoff: always available, even while disabled, and creates
  nothing — a failing agent degrades to a human, never to silence.

No models are added and no salon-entered data is created, so no
salon_data export/import section is needed; bookings made here
are ordinary online appointments and export with bookings.
"""
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from django.core.exceptions import ValidationError

from onlinebooking.branding import salon_branding
from onlinebooking.services import bookable_slots, create_online_booking

__all__ = [
    "FrontDeskAgent",
    "FrontDeskDisabled",
    "FrontDeskPolicy",
    "HandoffRequest",
    "LocalFrontDesk",
    "message_permitted",
]

CHANNELS = ("sms", "email")


class FrontDeskDisabled(ValidationError):
    """Raised by every front-desk operation while the salon's
    front desk is disabled (the kill switch, ADR 0008)."""


@dataclass(frozen=True)
class FrontDeskPolicy:
    """Per-salon front-desk switch. ``enabled`` defaults False:
    a salon runs no front desk until it explicitly enables one."""

    enabled: bool = False


@dataclass(frozen=True)
class HandoffRequest:
    """A request for a human at the desk. Pure value: creating one
    writes nothing, books nothing, and sends nothing."""

    salon_id: int
    reason: str = ""
    channel: str = ""
    client_id: int | None = None


def message_permitted(client, channel):
    """True only when ``client`` opted in to ``channel``.

    Fail closed: unknown channel, inactive record, or a missing
    opt-in flag all return False. Reads the client record's own
    ``sms_opt_in`` / ``email_opt_in`` — never a copied consent.
    """
    if channel not in CHANNELS or client is None:
        return False
    if not getattr(client, "active", False):
        return False
    flag = "sms_opt_in" if channel == "sms" else "email_opt_in"
    return bool(getattr(client, flag, False))


@runtime_checkable
class FrontDeskAgent(Protocol):
    """The contract a hosted agent's adapter is written against."""

    def availability(self, salon, service, day): ...
    def book(self, *, client, staff_member, service, start,
             end=None, note="", note_author=""): ...
    def branding(self, salon): ...
    def message_permitted(self, client, channel): ...
    def handoff(self, salon, *, reason="", channel="",
                client=None): ...


class LocalFrontDesk:
    """In-core ``FrontDeskAgent``: delegation only, no new logic
    beyond the kill switch and the consent check."""

    def __init__(self, policy=None):
        self.policy = policy if policy is not None else FrontDeskPolicy()

    def _require_enabled(self):
        if not self.policy.enabled:
            raise FrontDeskDisabled(
                "The AI front desk is disabled for this salon.")

    def availability(self, salon, service, day):
        self._require_enabled()
        return bookable_slots(salon, service, day)

    def book(self, *, client, staff_member, service, start,
             end=None, note="", note_author=""):
        self._require_enabled()
        return create_online_booking(
            client=client, staff_member=staff_member, service=service,
            start=start, end=end, note=note, note_author=note_author)

    def branding(self, salon):
        self._require_enabled()
        return salon_branding(salon)

    def message_permitted(self, client, channel):
        self._require_enabled()
        return message_permitted(client, channel)

    def handoff(self, salon, *, reason="", channel="", client=None):
        # Deliberately NOT gated by the kill switch (ADR 0008).
        return HandoffRequest(
            salon_id=salon.pk, reason=reason, channel=channel,
            client_id=client.pk if client is not None else None)
