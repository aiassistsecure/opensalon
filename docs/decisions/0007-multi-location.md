# 0007 — Multi-location direction (ML-1 groundwork)

Date: 2026-11-30. Status: decided (groundwork only).

A salon can have multiple physical **locations**. ML-1 adds the
`saloncore.Location` record (salon FK, name, address lines,
city/region/postal code, phone, timezone, `is_active`,
timestamps; unique name per salon) and the scoping helpers in
`saloncore/locations.py` (`active_locations`, `default_location`,
`locations_for_salon`). Locations are salon-entered data, so they
export/import through the `locations` section of salon_data.

What later items MUST do:

- New location-scoped models add a **nullable** `location` FK
  (existing rows and single-location salons stay valid) and
  resolve scope through the helpers in `saloncore/locations.py`,
  never by assuming one salon == one place.
- ML-1 deliberately does NOT retrofit bookings, checkout, or
  clients. The one exception made here is `Resource.location`
  (nullable, `SET_NULL`): a chair/room physically sits at a
  location, and the FK is migration-safe on an empty-by-default
  column.
- `default_location()` returns `None` when a salon has no active
  location; callers handle that instead of inventing one.
- Any new location-scoped section must join salon_data
  export/import in the same change (founding exportability rule).
