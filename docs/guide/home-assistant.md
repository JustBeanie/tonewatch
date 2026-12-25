# Home Assistant

There are two ways to connect. You can use either or both.

| | ToneWatch integration | MQTT |
| --- | --- | --- |
| You need | [HACS](https://hacs.xyz) and the API token | An MQTT broker |
| Events for each tone set | Yes | Yes |
| Source health | Yes | Yes |
| Switch and test button for each tone set | Yes | No |
| Recordings and live feeds in **Media** | Yes | No |
| Ready-made blueprints | Yes | No |

If you run ToneWatch as the [Home Assistant app](../install/home-assistant-addon.md), MQTT
is already set up when Home Assistant has a broker. Skip to
[Make an automation](#make-an-automation).

## Install the integration

1. In HACS, add `https://github.com/JustBeanie/ha-tonewatch` as a custom repository of
   type **Integration**.
2. Install **ToneWatch** and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration** and choose **ToneWatch**.
4. Enter ToneWatch's address, port `8099`, and the API token. Print the token with
   `docker compose exec tonewatch tonewatch token show`, or on Windows with
   `.\tonewatch.exe token show`.

## Connect with MQTT

Home Assistant needs the MQTT integration and a broker such as Mosquitto.

!!! note "Use the command line for this in 0.7.0"
    In version 0.7.0 the **Alerts** form always points an MQTT target at `localhost`. In
    Docker that's the ToneWatch container, not your broker.

On a Docker install, run this in the folder with your `compose.yml`, with your broker's
address and sign-in:

```sh
TOKEN=$(docker compose exec -T tonewatch cat /data/api_token)
curl -X POST http://localhost:8099/api/alert-targets \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"id": "home-assistant", "name": "Home Assistant", "type": "mqtt",
       "host": "192.168.1.10", "username": "tonewatch", "password": "your-password"}'
```

Then:

1. Open **Alerts** in ToneWatch and select **Send test** next to the new target.
2. Open **Alert routing** and tick **Pre-alert** and **Final** for your tone sets.
3. In Home Assistant, open **Settings → Devices & services → MQTT** and find the
   **ToneWatch** device.

The device has an event for each tone set, the last call, whether a call is active, and
the health of each source.

## Make an automation

This sends a notification when any page is detected. Replace `my-instance` with your
instance ID. On Docker, print it with
`docker compose exec tonewatch cat /data/instance_id`; elsewhere, it's in the `instance_id`
file in ToneWatch's data folder.

```yaml
alias: Notify on a page
triggers:
  - trigger: mqtt
    topic: tonewatch/my-instance/call
conditions:
  - condition: template
    value_template: "{{ trigger.payload_json.phase == 'pre_alert' and not trigger.payload_json.test }}"
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: "{{ trigger.payload_json.tone_set_names | join(', ') }}"
      message: Page detected
mode: queued
```

## Recording links

Set `TONEWATCH_PUBLIC_BASE_URL` to an address that Home Assistant can reach, such as
`http://192.168.1.20:8099`. ToneWatch uses it to put a full link to the recording in each
alert. On Docker, add it to `compose.override.yml` beside your password:

```yaml
services:
  tonewatch:
    environment:
      TONEWATCH_UI_PASSWORD: "choose-a-long-password"
      TONEWATCH_PUBLIC_BASE_URL: "http://192.168.1.20:8099"
```

Without it, the link is only a path and the message includes `recording_path_relative: true`.

Opening a recording link requires signing in to ToneWatch. Most speakers can't do that, so
to play recordings out loud, use the integration and its blueprints. With the Home Assistant
app, recordings are also under **Media**, in the `tonewatch` folder.

## MQTT topics

| Topic | What it carries |
| --- | --- |
| `tonewatch/<instance_id>/availability` | Whether ToneWatch is online |
| `tonewatch/<instance_id>/call` | Every call message, including `pre_alert` and `recording_ready` |
| `tonewatch/<instance_id>/health/<source_id>` | `online` or `offline` for each source |
| `tonewatch/<instance_id>/discovered` | Unmatched tones, if the target's `events` include `tone_discovered` |

The first part comes from the target's `topic` setting. Discovery messages are kept on the
broker under `homeassistant`.
