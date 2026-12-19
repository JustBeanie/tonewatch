# Quiet hours and alert routing

Two settings decide where a page goes once a tone set is detected:

- the **routing matrix**, which says which alert targets each tone set pages, and
  for which call phases
- **quiet hours**, weekly windows per tone set that suppress, downgrade, or reroute
  alerts

Both only change alert delivery. Detection, call records, recordings, CAD
correlation, and archive uploads always happen, inside or outside a quiet window.
Edit both in the web UI under **Alert routing**, or through the API.

## Call phases

A call can produce five alert events. The matrix groups them into three phases:

| Matrix phase | Alert events | Apprise template |
| --- | --- | --- |
| `pre_alert` | `pre_alert` | `pre_alert_template` |
| `final` | `recording_ready`, `closed` | `final_template` |
| `enriched` | `call_enriched`, `call_transcribed` | `enriched_template`, `transcribed_template` |

A target still only receives the events it subscribes to (`events`, or `phases`
for Meshtastic). A matrix cell can narrow that list but never widen it, so the
grid greys out phases a target does not subscribe to.

## The routing matrix

Without a matrix, each tone set pages the targets in its own `alert_targets`
list, with every event those targets subscribe to. Existing configurations keep
working this way and nothing is rewritten on upgrade.

The first time you save the grid, the matrix is created from exactly that
routing, so nothing changes until you change a checkbox. From then on the matrix
decides, and tone set `alert_targets` lists no longer route pages. **Use tone set
target lists** removes the matrix and returns to the old behavior.

Each cell names one row and one target:

```yaml
routing:
  timezone: America/Chicago   # default zone for quiet hours
  matrix:
    - {tone_set: engine-1, target: phones, phases: [pre_alert, final]}
    - {tone_set: engine-1, target: mesh, phases: [pre_alert]}
    - {agency: county-fire, target: broker, phases: [enriched]}
```

A row is either one tone set or every tone set of an agency (`agency:`). A call
that matches several tone sets is routed once per tone set, and the results are
merged. Deleting a tone set, agency, or alert target removes its cells.

## Quiet hours

Each tone set can have up to 20 windows:

```yaml
tone_sets:
  - id: engine-1
    timezone: America/Chicago   # optional; falls back to routing.timezone
    quiet_hours:
      - {days: [mon, tue, wed, thu, fri], start: "22:00", end: "06:00", action: downgrade}
      - {days: [sat, sun], start: "00:00", end: "00:00", action: route, route_targets: [duty-officer]}
```

- `start` and `end` are local `HH:MM` times. An `end` at or before `start` crosses
  midnight, and the window belongs to the day it starts on: Friday
  `22:00`–`06:00` covers Friday night into Saturday morning. Equal `start` and
  `end` cover a full 24 hours.
- The zone is the tone set's `timezone`, else `routing.timezone`, else the host's
  local zone. Use IANA names such as `America/New_York`.
- Windows use wall-clock time. On the spring-forward night a window that starts in
  the skipped hour begins at the first real minute after it; on the fall-back
  night the repeated hour is inside a window both times.
- The first window that covers the call's first detection time wins, and applies
  to every phase of that call, so a call that starts at 05:59 stays quiet when its
  recording is ready at 06:01.

### Actions

| Action | Effect |
| --- | --- |
| `suppress` | No alert is sent for this tone set. Nothing is recorded as a delivery attempt. |
| `downgrade` | The same targets are paged without audio and with `downgraded: true`. |
| `route` | The phases the matrix would send go to `route_targets` instead. |

What `downgrade` means per target type:

| Target | Downgraded delivery |
| --- | --- |
| Webhook | JSON body only, never the multipart recording upload, even with `include_audio`. Payload has `downgraded: true`. |
| Apprise | No recording attachment; the recording link still follows the usual rules. Payload has `downgraded: true`. |
| MQTT | Same topic; payload has `downgraded: true` so automations can skip sirens or announcements. |
| Meshtastic | Same text message. Mesh messages never carry audio or a priority flag. |
| Script | `recording_path` is not set. Payload has `downgraded: true`. |

No target has a separate critical or priority flag today. Use the `downgraded`
field in Home Assistant automations or webhook receivers to drop critical
notifications, sounds, or TTS.

When two tone sets of one call disagree, a target that one tone set pages
normally is never downgraded by the other.

## Drills and tests

Drills and the tone set **Test** button follow the matrix and quiet hours like real calls, and
their payloads stay marked `test: true` (drills also `drill: true`).

## Preview with replay

**Admin · Replay** shows, for each replayed item, which targets would fire for
each phase under the draft. Put `routing` or tone sets with `quiet_hours` in the
draft, and set **Alert time for quiet hours** to check a time inside a window.
Replay never sends an alert or writes a call.

## Worked example

County Fire wants every page on phones, the mesh only for the pre-alert, and no
audio overnight on weekdays. On weekends the duty officer gets the pages instead.

1. Under **Alert routing**, in the **Engine 1** row tick **Pre-alert** and
   **Final** for **Phones** and **Pre-alert** for **Mesh**, then **Save matrix**.
2. Choose **Engine 1** under **Quiet hours for**, set the timezone to
   `America/Chicago`, and add two windows:
   Monday to Friday `22:00`–`06:00` **Downgrade**, and Saturday and Sunday
   `00:00`–`00:00` **Route to other targets** with **Duty officer** ticked.
3. Upload a WAV in **Admin · Replay**, set the alert time to a Tuesday at 23:00,
   and run it: `pre_alert` lists `phones (downgraded), mesh (downgraded)`. At
   Saturday noon it lists `duty-officer`.

The API equivalents are `PUT /api/routing` and
`PUT /api/tonesets/{id}/quiet-hours`. Both need the CSRF token for browser
sessions, and both are recorded in the audit log and config history.
