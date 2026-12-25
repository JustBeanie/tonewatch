# Find tone frequencies

ToneWatch needs to know which tones your department uses. Most two-tone pages play
tone A for about a second, then tone B for about three.

## Let ToneWatch find them

This is the easiest way, and it captures the whole page.

!!! warning "Long second tones need a setting first"
    Discovery skips a page if any of its tones lasts longer than 3 seconds, and tone B
    often does. [Set `discovery.max_segment_s` to `6`](admin.md#edit-the-configuration-file)
    before you wait for a page.

1. Add your channel under **Sources** and leave ToneWatch running.
2. After a page goes out, open **Discovered tones**. The entry lists each tone's
   frequency and length, usually with a clip you can play.
3. Listen to the clip, then select **Create tone set**. The tones are already filled
   in.
4. Name it after the department and select **Save**.
5. [Link it to an alert target](../start.md#5-add-an-alert).

## Read a tone from the live spectrum

1. Open **Spectrum** and choose your source.
2. While a tone plays, select **Pause** and read **Dominant frequency**. A purity
   close to 1 means a clean tone.
3. For a page with a single long tone, select **Capture tone** to open a new tone set
   with that frequency filled in.

The spectrum covers 250 to 3000 Hz. One reading is only a starting point, so compare a
few pages before you rely on it.

## Enter tones you already know

Your department or a scanner database may list the frequencies. For a single long tone,
open **Tone sets**, select **New tone set** and fill in the form.

!!! note "Two-tone pages in 0.7.0"
    In version 0.7.0 the **New tone set** form has room for one tone only. Use
    **Discovered tones**, a [`tones.cfg` import](importing-tones-cfg.md) or the command
    below for a page with two.

On a Docker install, run this in the folder with your `compose.yml`, using your own
name and frequencies:

```sh
TOKEN=$(docker compose exec -T tonewatch cat /data/api_token)
curl -X POST http://localhost:8099/api/tonesets \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"id": "station-7", "name": "Station 7", "sequence": [
        {"freq_hz": 645.7, "min_s": 0.8},
        {"freq_hz": 716.1, "min_s": 2.5}]}'
```

`min_s` is the shortest length that counts. Set it a little below the real length, so
a clipped tone still matches.

## Use a recording

If you have a WAV file of a page, open **Analyze** and upload it to see the tones it
contains. The command line can also list the ones that match nothing:

```sh
tonewatch analyze file.wav --config config.yaml --discover
```

[Troubleshooting](troubleshooting.md#check-a-recording) shows how to run this with
Docker.
