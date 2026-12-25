# Get started

This page takes you from nothing to a test alert, using Docker and a network
audio stream because that needs no radio hardware. For other setups, follow your
[install guide](index.md#choose-your-install) first, then come back at
[step 3](#3-add-a-source).

You need:

- a computer with [Docker](https://docs.docker.com/get-docker/)
- the direct address of an audio stream for your channel, starting with `http`,
  `https`, `rtsp` or `rtsps`

## 1. Start ToneWatch

Make a folder for ToneWatch, open a terminal in it, and download the compose file:

```sh
curl -o compose.yml https://raw.githubusercontent.com/JustBeanie/tonewatch/main/docker/compose.stream.yml
```

Choose a password for the web page. Create a file named `compose.override.yml`
in the same folder, with your own password in the quotes:

```yaml
services:
  tonewatch:
    environment:
      TONEWATCH_UI_PASSWORD: "choose-a-long-password"
```

Then start it:

```sh
docker compose up -d
```

## 2. Sign in

Open <http://localhost:8099>. From another device, use your server's address
instead of `localhost`. Sign in with the password you chose.

!!! note "The API token is not your password"
    ToneWatch also creates an API token, for programs such as the Home Assistant
    integration. In version 0.7.0 the sign-in page doesn't accept it.

## 3. Add a source

A source is where ToneWatch listens.

1. Open **Sources** and find **Add source**.
2. Enter a name and set **Type** to **stream**.
3. Paste the stream's address into **Stream URL** and select **Save source**.

The new source shows a level in dBFS that moves with the audio. If it doesn't,
see [No audio from a source](guide/troubleshooting.md#no-audio-from-a-source).

For a sound card or RTL-SDR, see
[Add a sound card or RTL-SDR](install/docker.md#add-a-sound-card-or-rtl-sdr).

## 4. Add your tones

A tone set describes one department's page: which tones, in which order, and for
how long. Pick the way that fits what you know:

| What you know | Do this |
| --- | --- |
| Nothing yet | Wait for a page. ToneWatch collects tones it doesn't recognize, and you can turn them into a tone set. [Raise one setting first](guide/finding-frequencies.md#let-tonewatch-find-them), or it can skip pages with a long second tone. |
| The frequencies | [Enter them yourself](guide/finding-frequencies.md#enter-tones-you-already-know). |
| You have a `tones.cfg` file | [Import it](guide/importing-tones-cfg.md). |

## 5. Add an alert

1. Open **Alerts** and add a target. **apprise** reaches phones, email and chat
   apps; its [guide](guide/apprise.md) has ready-made examples.
2. Select **Send test** next to the new target and check that the message arrives.
3. Open **Alert routing**. In your tone set's row, tick **Pre-alert** and
   **Final** for the target, then select **Save matrix**.

!!! warning "Don't skip the routing step"
    A tone set you create in the web page isn't linked to any target. Until you
    tick a box in **Alert routing**, pages are recorded but nobody is told.

## 6. Test the whole path

Open **Tone sets** and select **Test** next to your tone set. The alert should
arrive, marked as a test.

To test detection too, open **Admin · Drill**, choose your source and tone set,
and start a drill. ToneWatch plays the tones into the source and handles them
like a real page. This sends real alerts, marked as a drill, to every target the
tone set reaches, so tell people first.

## What to do next

- Leave ToneWatch running beside your normal pager for a while and compare.
- [Tune detection](guide/tuning.md) if it misses pages or alerts too often.
- [Connect Home Assistant](guide/home-assistant.md).
- [Make a backup](guide/admin.md#backup-and-restore) once you like your setup.
