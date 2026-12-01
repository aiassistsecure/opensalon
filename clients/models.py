import datetime

from django.db import models

from saloncore.models import Salon, StrictConstraints

# N-M17: StrictConstraints rollout (NEDB DYOR §9.3/§9.4) — declared
# Meta.constraints are enforced in the app layer on save(), since
# schemaless NEDB creates no database-level constraints.


class Client(StrictConstraints):
    """A salon client.

    Opt-ins default to False: appointment reminders and marketing
    may only ever be sent to clients who have explicitly opted in.
    ``sms_opt_in`` and ``email_opt_in`` are independent and both
    start False.
    """

    salon = models.ForeignKey(
        Salon, on_delete=models.CASCADE, related_name="clients"
    )
    # Stable id from the system the record was imported from, kept
    # under a generic (not provider-named) field: imports key on
    # (salon, external_id) so re-imports update in place. Blank for
    # clients created directly in OpenSalon.
    external_id = models.CharField(max_length=64, blank=True)
    first_name = models.CharField(max_length=80)
    last_name = models.CharField(max_length=80)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=32, blank=True)
    sms_opt_in = models.BooleanField(default=False)
    email_opt_in = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    # Whole source record preserved verbatim (DYOR section 9),
    # mirroring bookings.Appointment.payload and catalog
    # Product.payload: fields with no mapped column here are
    # retained in ``payload``, never dropped on import. Empty
    # dict for clients created directly in OpenSalon.
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["last_name", "first_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["salon", "external_id"],
                condition=models.Q(external_id__gt=""),
                name="uniq_client_external_id_per_salon",
            )
        ]

    def __str__(self):
        return f"{self.first_name} {self.last_name}"


class ClientNote(models.Model):
    """A persistent client record note.

    Persistent on the client profile across visits; appointment-only
    notes live in the bookings app, never here.
    """

    client = models.ForeignKey(
        Client, on_delete=models.CASCADE, related_name="notes"
    )
    body = models.TextField()
    author_name = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        text = self.body[:47] + "..." if len(self.body) > 50 else self.body
        return f"Note for {self.client}: {text}"


class FormTemplate(models.Model):
    """A salon-defined digital form (DF-1 foundation).

    ``fields`` is a JSON list of field definitions, each a dict
    ``{key, label, type, required}`` — the salon's own form shape,
    kept as data so no form layout is ever hard-coded in core.
    Scoped to one salon; templates never leak across salons.
    """

    salon = models.ForeignKey(
        Salon, on_delete=models.CASCADE, related_name="form_templates"
    )
    name = models.CharField(max_length=120)
    fields = models.JSONField(default=list, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["salon", "name"],
                name="uniq_form_template_name_per_salon",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.salon})"


class FormSubmission(models.Model):
    """One client's submitted answers to a FormTemplate.

    Stored on the client record (via the client FK) so a client's
    form history lives with their profile. ``answers`` is a JSON
    dict keyed by the template's field keys.
    """

    client = models.ForeignKey(
        Client, on_delete=models.CASCADE, related_name="form_submissions"
    )
    template = models.ForeignKey(
        FormTemplate, on_delete=models.CASCADE,
        related_name="submissions",
    )
    answers = models.JSONField(default=dict, blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-submitted_at"]

    def __str__(self):
        return f"{self.template.name} for {self.client} @ {self.submitted_at}"


class PatchTestRecord(models.Model):
    """A patch test performed for a client (DF-1 foundation).

    A performed patch test expires: it is current on and before
    ``expires_on`` and stale after it. Booking enforcement of a
    current patch test is DF-2; this model only records the fact
    and answers the currency question.
    """

    client = models.ForeignKey(
        Client, on_delete=models.CASCADE, related_name="patch_tests"
    )
    performed_on = models.DateField()
    result = models.CharField(max_length=32)
    expires_on = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-performed_on"]

    def is_current(self, on_date=None):
        """True while the test is in force on ``on_date``.

        Current from the day it was performed through its expiry
        date inclusive; stale the day after expiry (and not yet
        current before it was performed). Defaults to today.
        """
        if on_date is None:
            on_date = datetime.date.today()
        return self.performed_on <= on_date <= self.expires_on

    def __str__(self):
        return (
            f"Patch test for {self.client}: {self.result} "
            f"{self.performed_on} → {self.expires_on}"
        )
