# Listen live

Play a source in your browser, or on a speaker, as it happens. This is off until you
turn it on.

!!! warning "Check the rules first"
    Rebroadcasting radio may be regulated by law and by the terms of your audio source.
    You are responsible for having permission and following the rules that apply to you.

## Listen in your browser

1. Open **Settings** and turn on **Enable live streaming**.
2. Open **Sources** and select **Listen live** next to a source.

If the setting won't save, set `live_stream.enabled` to `true` in the
[configuration file](admin.md#edit-the-configuration-file).

## Use another player

While a source is playing, select **Copy player URL** and paste the address into a player
such as VLC.

The address works for one source and expires after an hour by default. Anyone who has it
can listen until then, so don't post it publicly. To cut off every address at once, use
**Rotate live secret** under **Admin · Credentials**.

## Play it through Home Assistant

The [ToneWatch integration](https://github.com/JustBeanie/ha-tonewatch) adds live feeds
to the **Media** tab, which is the easiest way.

Without it, ask the API for a new address each time you want to play:

```sh
curl -X POST "http://localhost:8099/api/sources/scanner/live-url?external=true" \
  -H "Authorization: Bearer $TOKEN"
```

The reply has `url` and `expires_at`. `external=true` builds the address from
[`TONEWATCH_PUBLIC_BASE_URL`](home-assistant.md#recording-links), which a separate
player needs. Pass the address to your speaker:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.kitchen
data:
  media_content_id: "https://tonewatch.example/api/sources/scanner/live.mp3?t=..."
  media_content_type: audio/mpeg
```

## Limits

These are in the `live_stream` section of the configuration.

| Setting | Default | Meaning |
| --- | ---: | --- |
| `bitrate_kbps` | `48` | MP3 quality, from 32 to 128. |
| `max_listeners_per_source` | `4` | Listeners allowed on one source. |
| `max_listeners_total` | `12` | Listeners allowed on all sources. |
| `token_ttl_s` | `3600` | How long an address works, in seconds. |

To keep one source private, set its `live_stream_enabled` to `false`. Players can't skip
back, because the stream is live only.
