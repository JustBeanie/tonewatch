# ADR 0015: Alert routing matrix and quiet hours

## Status

Accepted for v0.7.0.

## Context

Tone sets choose targets through their `alert_targets` list, and each target
filters by its own `events` (or `phases`). With Apprise, Meshtastic, MQTT, and
webhooks side by side, users need per-cell phase control and quiet hours. The
configuration has no schema version field and no migration step.

## Decision

- Add `routing: {timezone, matrix}` to the configuration and `quiet_hours` plus
  `timezone` to each tone set. All fields are optional with empty defaults, so
  every existing file still validates.
- **No schema version.** `routing.matrix: null` means "route as before" and is
  evaluated by deriving the legacy matrix on the fly. The configuration on disk is
  never rewritten on load. The migration is the pure function
  `alerts.routing.materialize`, which the UI runs implicitly when the grid is
  first saved. Its result routes every phase identically, which the tests check
  against a reimplementation of the old routing on several fixtures.
- Cells group events into `pre_alert`, `final` (`recording_ready` and `closed`),
  and `enriched`. A target's own event list still applies, so a cell can only
  narrow. That keeps migration exact without copying event lists into cells.
- Quiet hours use wall-clock local time through `zoneinfo`, the first matching
  window wins, and the call's first detection time decides for all its phases.
- Removing a tone set, agency, or target prunes matching cells in
  `replace_config`. An explicit routing write is validated strictly.

## Consequences

- A configuration without a matrix behaves exactly as before, and GET/PUT of
  `/api/config` round-trips it unchanged.
- Once a matrix exists, tone set `alert_targets` lists no longer route pages. The
  UI says so and offers a reset.
- A later schema version field can still be added; nothing here depends on one.
