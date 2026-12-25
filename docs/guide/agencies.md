# Agencies

An agency is the department or service behind a tone set. Agencies are optional. They add
a name to your alerts, group tone sets for routing, and show calls on the map.

## Add an agency

1. Open **Agencies** and start a new one.
2. Give it an ID such as `county-fire`, a name, and a short name for small screens and
   mesh messages.
3. Choose a kind: `fire`, `ems`, `police`, `rescue`, `dispatch` or `other`.
4. Enter an address and its latitude and longitude, or pick the spot on the map.
5. Under **Linked tone sets**, tick the tone sets that belong to it.
6. Select **Save agency**.

If you use a [CAD feed](cad.md), add the names your dispatch system uses for the agency.
Upper and lower case don't matter, and you can add up to 20. **Unmatched CAD agencies**
lists names that no agency has claimed yet.

## Show its coverage area

Paste or upload a GeoJSON `Polygon` or `MultiPolygon`. You can draw one at
[geojson.io](https://geojson.io).

GeoJSON puts longitude first, and each ring must end at the point where it started:

```json
{"type":"Polygon","coordinates":[[[-105.1,40.1],[-105.0,40.1],[-105.0,40.2],[-105.1,40.1]]]}
```

An area can have up to 10,000 points and 256 KiB of text.

## Turn on map tiles

The map has no background at first, so ToneWatch doesn't contact any map service. To add
one, set `map.tile_url` in the
[configuration file](admin.md#edit-the-configuration-file).

A tile provider sees the IP address of everyone who opens the map and the area they look
at, so choose one you trust.

## Use the API

Everything above is also available at `/api/agencies`. Link a tone set by setting its
`agency_id`.
