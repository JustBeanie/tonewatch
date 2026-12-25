# CAD incidents

If your dispatch center publishes its incidents, ToneWatch can match each page to one
and add the incident type and address to the call. CAD stands for computer-aided dispatch.

## Connect a feed

You need [icad2mqtt](https://github.com/JustBeanie/icad2mqtt) publishing to an MQTT broker.

1. Open **CAD feeds** and select **Add feed**.
2. Enter a name and the broker's `host`, or the ID of an MQTT alert target that already
   uses the same broker. Use one or the other, not both.
3. Leave `base_topic` as `911/cad` unless you changed it in icad2mqtt, then save. The feed
   should show **Connected**.
4. Add your dispatch system's names for each department to its [agency](agencies.md).
   **Unmatched CAD agencies** lists the ones still missing.

An incident matches a page if it's between 3 minutes before and 5 minutes after it. You can
change both limits on the feed.

## How it works

ToneWatch can subscribe to the versioned JSON contract published by
[icad2mqtt](https://github.com/JustBeanie/icad2mqtt). Configure a CAD feed with
an MQTT host (or an existing MQTT alert target), its base topic (normally
`911/cad`), and the feed's correlation windows. The retained incidents
snapshot is authoritative; transition events fill the gaps between snapshots.

CAD payloads are untrusted. ToneWatch validates the schema, timestamps,
string lengths, incident count, and payload size before storing anything.

## Keep addresses private

Incident addresses and cross streets are stored in SQLite and follow the call
retention policy. Use broker ACLs so only the ToneWatch subscriber can read
the CAD topics, and restrict access to the ToneWatch API and database.

When an [archive target](archive.md) is configured, each call's sidecar carries
its CAD incident, including the address and cross streets, and any transcript.
Archived copies follow the remote store's retention, not ToneWatch's.

## Add incidents to alerts

Enrichment notifications use the existing alert dispatcher. Webhook and MQTT
targets opt in by adding `call_enriched` to their event list. Meshtastic
targets opt in by adding it to `phases`; CAD type and address are sent to the
mesh only when the configured template explicitly uses `{cad_type}` or
`{cad_address}`. Home Assistant discovery exposes those two fields as event
attributes on the call entity.

Home Assistant stores entity attributes in its recorder history, so an address
that reaches an event attribute (through MQTT discovery or the ToneWatch
integration's `call_enriched` event) follows the recorder's `purge_keep_days`,
not the ToneWatch call retention. To keep addresses out of Home Assistant
history, leave `call_enriched` off the MQTT target's events, or exclude the
ToneWatch event entities from the recorder.
