# Home Assistant app

ToneWatch is available as an app (formerly called an add-on) for Home
Assistant. It runs the same image as the Docker install and opens from the Home
Assistant sidebar.

!!! warning "Experimental"
    Sound card and RTL-SDR capture through the app hasn't been confirmed on real
    hardware. A network stream is the safest way to start. Keep a separate,
    tested way to receive pages.

## Before you start

- You need Home Assistant OS, on an amd64 or aarch64 machine. Home Assistant
  Container has no app store, so use the [Docker install](docker.md) there.
- To get alerts in Home Assistant, have an MQTT broker app such as Mosquitto
  running and the MQTT integration set up.

## Install the app

1. Add the app repository to Home Assistant:

    [Add the repository](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FJustBeanie%2Fha-addons){ .md-button .md-button--primary }

    To add it by hand, go to **Settings → Apps → App store**, open the **⋮**
    menu, choose **Repositories**, and paste:

    ```text
    https://github.com/JustBeanie/ha-addons
    ```

2. Find **ToneWatch** in the store and select **Install**. If it isn't listed,
   open the **⋮** menu and choose **Check for updates**.
3. Select **Start**. The default options work for most installs.
4. Select **Open Web UI**. Home Assistant signs you in, so there is no token to
   enter.

## Set up your first alert

1. In ToneWatch, open **Sources** and add your radio feed.
2. [Find your tones](../guide/finding-frequencies.md) and save them as a tone set.
3. Open **Alert routing**, tick the boxes for your tone set, and select **Save
   matrix**. A new tone set alerts nobody until you do.
4. In Home Assistant, go to **Settings → Devices & services → MQTT** and look for
   the ToneWatch device. It has an event for each tone set, the last call, and
   the health of each source.

ToneWatch creates its MQTT alert target the first time it starts and gets the
broker's sign-in from Home Assistant. For automations, see the
[Home Assistant recipes](../guide/home-assistant.md).

## Options

Restart the app after you change an option.

| Option | Default | What it does |
| --- | --- | --- |
| `log_level` | `info` | How much detail goes in the log. |
| `mqtt_mode` | `supervisor` | `supervisor` uses Home Assistant's broker, `manual` uses only the MQTT targets you add, and `off` stops all MQTT alerts. |
| `public_base_url` | empty | The address used for recording links in alerts. The app doesn't open a network port, so leave this empty unless you provide your own route to it. A Home Assistant sidebar address won't work. |
| `ui_password` | empty | A password for direct access to ToneWatch. Opening it through Home Assistant doesn't ask for it. |

## Recordings and backups

Recordings are saved in `/media/tonewatch`. To play them, open **Media** in Home
Assistant and look for the `tonewatch` folder.

ToneWatch keeps listening while Home Assistant backs up the app.

## Add the ToneWatch integration

The optional [ToneWatch integration](https://github.com/JustBeanie/ha-tonewatch)
adds live feeds, a tone set switch, and a test button. It asks for ToneWatch's
API token, and the app's web UI doesn't show that token.

If you have a shell that can run Docker commands on the Home Assistant host, find
the ToneWatch container's name:

```sh
docker ps --filter name=tonewatch --format '{{.Names}}'
```

Then print the token, using that name:

```sh
docker exec CONTAINER_NAME tonewatch token show
```

Treat the token like a password. Without that shell access, use MQTT instead.
