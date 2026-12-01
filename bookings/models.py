from decimal import Decimal

from django.db import models

from clients.models import Client
from saloncore.models import Salon, Service, StrictConstraints

# N-M17: StrictConstraints rollout (NEDB DYOR §9.3/§9.4) — declared
# Meta.constraints are enforced in the app layer on save(), since
# schemaless NEDB creates no database-level constraints.
from team.models import StaffMember


class Appointment(StrictConstraints):
    """A booked appointment in the day book.

    One appointment links one client, one staff member, and an ordered
    service stack, with a single start and end. The primary service
    remains the appointment's service FK.
    """

    class Status(models.TextChoices):
        BOOKED = "booked", "Booked"
        CONFIRMED = "confirmed", "Confirmed"
        ARRIVED = "arrived", "Arrived"
        IN_SERVICE = "in_service", "In service"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        NO_SHOW = "no_show", "No show"

    class Origin(models.TextChoices):
        ONLINE = "online", "Online"
        PHONE = "phone", "Phone"
        WALK_IN = "walk_in", "Walk-in"
        UNKNOWN = "unknown", "Unknown"

    class DepositState(models.TextChoices):
        NONE = "none", "No deposit due"
        DUE = "due", "Deposit due"

    # Stable id from the system the record was imported from, kept
    # under a generic (not provider-named) field: imports key on it
    # so re-imports update in place. Blank for appointments created
    # directly in OpenSalon. Source ids are globally unique, so the
    # uniqueness scope is the id itself.
    external_id = models.CharField(max_length=64, blank=True)
    client = models.ForeignKey(
        Client, on_delete=models.CASCADE, related_name="appointments"
    )
    staff_member = models.ForeignKey(
        StaffMember, on_delete=models.CASCADE, related_name="appointments"
    )
    service = models.ForeignKey(
        Service, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="appointments"
    )
    # Verbatim service name snapshot, captured at import/creation
    # time. Lets an appointment whose service is absent from the
    # price book still render in the day book, and keeps the name
    # if the service is later removed.
    service_name = models.CharField(max_length=200, blank=True)
    # Ordered snapshots of the extra services chosen by the desk. Each
    # records its menu ID, name, total minutes and booked phase lengths.
    # A single insert saves the whole stack on embedded NEDB.
    additional_services = models.JSONField(default=list, blank=True)
    start = models.DateTimeField()
    end = models.DateTimeField()
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.BOOKED
    )
    # How the appointment originated. Defaults to "unknown" so
    # existing and imported rows stay honestly unknown; only a
    # creation path that knows its channel sets a specific value
    # (e.g. online booking sets "online").
    origin = models.CharField(
        max_length=20, choices=Origin.choices, default=Origin.UNKNOWN
    )
    # The desk's own price for THIS appointment, set from the
    # client card when the visit's price differs from the book
    # (a discount, an add-on folded in, a correction). NULL means
    # the price book speaks; a value means the card spoke. The
    # book row itself is never mutated by a visit-level edit.
    price_override = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    # The deposit obligation recorded when the booking was made
    # (online booking, from the salon's DepositPolicy): how much
    # the guest owes to hold the booking, and that it is still
    # owed. This records the obligation only — money actually
    # taken lives in checkout.Deposit, never here, so a due
    # deposit can never be mistaken for money on file.
    deposit_due_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    deposit_state = models.CharField(
        max_length=20, choices=DepositState.choices,
        default=DepositState.NONE,
    )
    # Service recovery (SR-1): a corrective / redo visit links back
    # to the original appointment it corrects. SET_NULL so deleting
    # the original never deletes the corrective visit; the link
    # simply becomes unrecorded. NULL for ordinary appointments.
    corrective_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="corrective_appointments"
    )
    # What the guest was promised for the corrective visit (a free
    # redo, a specific stylist, a timeline), in the salon's own
    # words. Blank when nothing was promised / not a recovery visit.
    recovery_promise = models.TextField(blank=True, default="")
    # Standing series (SA-1): a generated occurrence keys back to
    # its series + occurrence date; the pair is unique (below) so
    # re-running generation never duplicates an occurrence. NULL
    # for ordinary appointments.
    standing_series = models.ForeignKey(
        "StandingSeries", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="appointments"
    )
    occurrence_date = models.DateField(null=True, blank=True)
    # Whole source record preserved verbatim (DYOR section 9),
    # so fields with no mapped column here — the source ``price``
    # included — are retained, never dropped on import.
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start"]
        constraints = [
            models.UniqueConstraint(
                fields=["external_id"],
                condition=models.Q(external_id__gt=""),
                name="uniq_appointment_external_id",
            ),
            models.UniqueConstraint(
                fields=["standing_series", "occurrence_date"],
                condition=models.Q(standing_series__isnull=False),
                name="uniq_series_occurrence_date",
            ),
        ]

    def __str__(self):
        name = self.service.name if self.service else self.service_name
        return f"{self.client} — {name or 'Unknown service'} at {self.start}"

    @classmethod
    def from_db(cls, db, field_names, values):
        appointment = super().from_db(db, field_names, values)
        # Existing native NEDB documents have no stored key for this column.
        if "additional_services" in field_names and appointment.additional_services is None:
            appointment.additional_services = []
        return appointment


class SignedLinkToken(models.Model):
    """A single-use signed-link token for ONE appointment (SSR-1).

    Backs the guest-facing reschedule/cancel links SSR-2 will
    render: the raw token travels in the link, and only its
    SHA-256 hash is stored here — a database leak never yields a
    usable link. Each token is bound to exactly one appointment
    and one purpose (``scope``: reschedule OR cancel), expires,
    and can be consumed at most once or revoked by the desk.

    This is system/security state, not salon-entered data: it is
    deliberately NOT part of the salon_data export (precedent:
    SYNC-3 SyncStatus). Exporting live credential hashes would be
    a security hole, and a consumed/expired token has no meaning
    in another salon's book.
    """

    class Scope(models.TextChoices):
        RESCHEDULE = "reschedule", "Reschedule"
        CANCEL = "cancel", "Cancel"

    appointment = models.ForeignKey(
        Appointment, on_delete=models.CASCADE,
        related_name="signed_link_tokens"
    )
    scope = models.CharField(max_length=20, choices=Scope.choices)
    # SHA-256 hex digest of the raw token. The raw token itself is
    # never stored, logged, or recoverable from this row.
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["appointment", "scope"]),
        ]

    def __str__(self):
        return f"{self.get_scope_display()} token for appointment {self.appointment_id}"

    @property
    def is_expired(self):
        from django.utils import timezone
        return timezone.now() >= self.expires_at

    @property
    def is_usable(self):
        return (
            self.used_at is None and self.revoked_at is None
            and not self.is_expired
        )


class Break(StrictConstraints):
    """Time a stylist is blocked off inside the day: a lunch, a
    breather, a school run. Not an appointment — no client, no
    service, no money — but the day book draws it and the
    availability math treats the span as busy all the same.
    ``paid`` is the desk's own record of whether the time is on
    the clock; it changes nothing about availability, only how
    the block reads."""

    staff_member = models.ForeignKey(
        StaffMember, on_delete=models.CASCADE, related_name="breaks"
    )
    start = models.DateTimeField()
    end = models.DateTimeField()
    paid = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start"]

    def __str__(self):
        return f"{self.staff_member} — break at {self.start}"


class TurnEntry(models.Model):
    """One guest in the FREE TURN walk-in queue.

    A walk-in guest who is not on the day book yet: they arrive
    (at the desk, by phone, or by scanning the door QR code), wait
    for the next available stylist, and are called, seated, done.
    Queue order is arrival order — ``created_at`` among the
    waiting entries — so no position number is stored. The turn
    is "taken" by the ``assigned_staff`` member who seats the
    guest; ``requested_staff`` records a guest's own preference
    and does not change who is credited with the turn.
    """

    class Status(models.TextChoices):
        WAITING = "waiting", "Waiting"
        CALLED = "called", "Called"
        IN_SERVICE = "in_service", "In service"
        DONE = "done", "Done"
        PASSED = "passed", "Passed"
        LEFT = "left", "Left"

    class Source(models.TextChoices):
        DESK = "desk", "Desk"
        QR = "qr", "QR"
        PHONE = "phone", "Phone"

    salon = models.ForeignKey(
        Salon, on_delete=models.CASCADE, related_name="turn_entries"
    )
    guest_name = models.CharField(max_length=200)
    phone = models.CharField(max_length=40, blank=True)
    service = models.ForeignKey(
        Service, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="turn_entries"
    )
    requested_staff = models.ForeignKey(
        StaffMember, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="turn_entries_requested"
    )
    assigned_staff = models.ForeignKey(
        StaffMember, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="turn_entries_assigned"
    )
    # The day-book appointment this turn became, when the desk
    # converted it (bookings.turns.convert_to_appointment). NULL
    # while the entry is only a queue entry; set exactly once.
    appointment = models.ForeignKey(
        Appointment, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="turn_entries"
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.WAITING
    )
    source = models.CharField(
        max_length=10, choices=Source.choices, default=Source.DESK
    )
    called_at = models.DateTimeField(null=True, blank=True)
    seated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.guest_name} — {self.get_status_display()}"


class WaitlistEntry(models.Model):
    """One guest on the waitlist for a day they couldn't book.

    A guest who can't get the slot they want leaves their name,
    phone, service, an optional preferred stylist, and the date
    they're hoping for. When an appointment on that date is
    cancelled, the desk sees the matching entries on the day
    book and offers the slot: ``offered`` records the offer,
    ``booked`` the entry's landing as a real appointment (kept
    on ``appointment``), ``left`` that the guest gave up, and
    ``expired`` that the date passed unbooked. No messaging
    happens here — the desk makes the call; this is the list
    they work from. Order is arrival order, like the turn queue.
    """

    class Status(models.TextChoices):
        WAITING = "waiting", "Waiting"
        OFFERED = "offered", "Offered"
        BOOKED = "booked", "Booked"
        EXPIRED = "expired", "Expired"
        LEFT = "left", "Left"

    salon = models.ForeignKey(
        Salon, on_delete=models.CASCADE, related_name="waitlist_entries"
    )
    guest_name = models.CharField(max_length=200)
    phone = models.CharField(max_length=40, blank=True)
    service = models.ForeignKey(
        Service, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="waitlist_entries"
    )
    preferred_staff = models.ForeignKey(
        StaffMember, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="waitlist_entries_preferred"
    )
    target_date = models.DateField()
    # The day-book appointment this entry became when the desk
    # booked the offered slot. NULL while the entry is only a
    # waitlist entry; set exactly once, by the Book action.
    appointment = models.ForeignKey(
        Appointment, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="waitlist_entries"
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.WAITING
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.guest_name} — {self.get_status_display()}"


class AppointmentNote(models.Model):
    """An appointment-only note.

    Attached to one appointment only; it does not persist on the
    client profile across visits. Persistent client record notes
    live in the clients app as ``ClientNote`` — the two kinds never
    blur.
    """

    appointment = models.ForeignKey(
        Appointment, on_delete=models.CASCADE, related_name="notes"
    )
    body = models.TextField()
    author_name = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        text = self.body[:47] + "..." if len(self.body) > 50 else self.body
        return f"Note for appointment {self.appointment_id}: {text}"


class StandingSeries(StrictConstraints):
    """A standing (recurring) appointment: same client, stylist and
    service on a fixed weekday/time every week, fortnight, or every
    N weeks. ``bookings.standing.generate_appointments`` forward-
    generates the concrete Appointment rows; the series itself is
    the salon-entered truth and is fully exportable (salon_data
    ``standing_series`` section)."""

    class Cadence(models.TextChoices):
        WEEKLY = "weekly", "Weekly"
        FORTNIGHTLY = "fortnightly", "Fortnightly"
        EVERY_N_WEEKS = "every_n_weeks", "Every N weeks"

    client = models.ForeignKey(
        Client, on_delete=models.CASCADE, related_name="standing_series"
    )
    staff_member = models.ForeignKey(
        StaffMember, on_delete=models.CASCADE,
        related_name="standing_series"
    )
    service = models.ForeignKey(
        Service, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="standing_series"
    )
    cadence = models.CharField(
        max_length=20, choices=Cadence.choices, default=Cadence.WEEKLY
    )
    # Weeks between occurrences. Derived from cadence on save for
    # weekly (1) / fortnightly (2); the salon's own N for
    # every_n_weeks.
    interval_weeks = models.PositiveIntegerField(default=1)
    weekday = models.IntegerField(choices=[
        (0, "Monday"), (1, "Tuesday"), (2, "Wednesday"),
        (3, "Thursday"), (4, "Friday"), (5, "Saturday"),
        (6, "Sunday"),
    ])
    start_time = models.TimeField()
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    occurrence_count = models.PositiveIntegerField(null=True, blank=True)
    active = models.BooleanField(default=True)
    # SA-2: occurrence dates the desk moved away from this series
    # (bookings.standing.move_occurrence). Stored as ISO date
    # strings; generation skips them so a moved occurrence is
    # never resurrected. The moved appointment itself is detached.
    skipped_dates = models.JSONField(default=list, blank=True)
    # SA-2: date the whole series was cancelled via
    # bookings.standing.cancel_series (future occurrences were
    # cancelled, past ones untouched). NULL while not cancelled.
    cancelled_on = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_date", "start_time"]

    def save(self, *args, **kwargs):
        if self.cadence == self.Cadence.WEEKLY:
            self.interval_weeks = 1
        elif self.cadence == self.Cadence.FORTNIGHTLY:
            self.interval_weeks = 2
        elif not self.interval_weeks or self.interval_weeks < 1:
            self.interval_weeks = 1
        super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"{self.client} — {self.get_cadence_display()} "
            f"{self.get_weekday_display()} {self.start_time}"
        )


class RewindRestoreRequest(models.Model):
    """A confirmed intent to restore the day book to a past moment (RW-1).

    The restore-confirm stub records intent only: creating this
    row performs NO restore and mutates no appointment. Restoring
    itself is out of scope. This is operator/system state, not
    salon-entered data, so it is deliberately NOT part of the
    salon_data export (precedent: SignedLinkToken).
    """

    salon = models.ForeignKey(
        Salon, on_delete=models.CASCADE, related_name="rewind_restore_requests"
    )
    day = models.DateField()
    as_of = models.DateTimeField()
    requested_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-requested_at"]

    def __str__(self):
        return f"Restore intent for {self.day} as of {self.as_of} (not performed)"
