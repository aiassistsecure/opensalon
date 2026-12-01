"""Multi-location scoping helpers (ML-1).

The single place later code should ask "which locations does
this salon have?" instead of re-deriving querysets. Rules
(recorded in docs/decisions/0007-multi-location.md):

- ``active_locations(salon=None)``: active locations, optionally
  scoped to one salon, ordered as the model orders them.
- ``default_location(salon=None)``: the first active location
  (by name within the salon), or ``None`` when a salon has no
  active location yet -- callers must handle ``None``; ML-1 does
  not invent a location for a salon that has none.
- Later location-scoped models add a nullable ``location`` FK
  and filter through these helpers; they never assume a salon
  has exactly one location.
"""
from saloncore.models import Location


def active_locations(salon=None):
    qs = Location.objects.filter(is_active=True)
    if salon is not None:
        qs = qs.filter(salon=salon)
    return qs


def locations_for_salon(salon):
    return Location.objects.filter(salon=salon)


def default_location(salon=None):
    return active_locations(salon).first()
