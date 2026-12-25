# Troubleshooting

Find your problem, then try the fixes in order.

| Problem | Go to |
| --- | --- |
| I can't open the page or sign in | [Can't sign in](#cant-sign-in) |
| The source shows no level | [No audio from a source](#no-audio-from-a-source) |
| A page went out but there's no call | [A page was missed](#a-page-was-missed) |
| The call is listed but nobody was alerted | [No alert arrived](#no-alert-arrived) |
| It alerts when there's no page | [False alarms](#false-alarms) |
| Home Assistant shows nothing | [Nothing in Home Assistant](#nothing-in-home-assistant) |

## Can't sign in

**The page doesn't open.** On Docker, run `docker compose ps` and check that ToneWatch is
running. On Windows, run `.\tonewatch.exe service status`. From another device, use the
server's address instead of `localhost`.

**The password is refused.** In version 0.7.0 the page accepts only a password you set, not
the API token. If you never set one, add `TONEWATCH_UI_PASSWORD`
([Docker](../install/docker.md#set-a-password-and-start),
[Windows](../windows.md#set-a-password-and-start)) and restart.

**You forgot the password.** Changing `TONEWATCH_UI_PASSWORD` has no effect once a password
is stored. Delete the stored one, then restart to set it again. On Docker:

```sh
docker compose exec tonewatch rm /data/ui_password
docker compose up -d --force-recreate
```

On Windows, stop the service, delete `%PROGRAMDATA%\tonewatch\ui_password`, set the
variable again and start the service.

After five wrong tries, wait 15 minutes.

## No audio from a source

- **Network stream:** open the same address in a player such as VLC on the same machine. If
  that fails too, the problem is the stream.
- **Sound card:** run `docker compose exec tonewatch tonewatch devices`. If your card is
  missing, the container can't see it, so check that you used the
  [sound card compose file](../install/docker.md#pick-a-compose-file).
- **Very quiet:** turn up the scanner or the input level. Tones quieter than -45 dBFS are
  ignored.
- **RTL-SDR:** make sure the host isn't
  [holding the dongle](../install/docker.md#free-the-rtl-sdr-dongle) and that no other
  program is using it.

**Admin · System health** shows when each source last had a problem, and the error.

## A page was missed

1. Check that the source had audio when the page went out.
2. Check that the tone set is turned on under **Tone sets**.
3. Open **Discovered tones**. If the page is there, ToneWatch heard it but your tone set
   didn't match. Compare the frequencies and lengths.
4. If it isn't there, [check a recording](#check-a-recording) of the page.
5. Adjust one setting at a time with [Tune detection](tuning.md#pages-are-missed).

## No alert arrived

1. Open **Alerts** and select **Send test**. If it fails, fix the error it shows.
2. Open **Alert routing** and check that the tone set has boxes ticked for that target.
   A new tone set has none.
3. On the same page, look for [quiet hours](alert-routing.md#quiet-hours) that cover the
   time of the call.
4. Open **Admin · Deliveries** to see every attempt and the reason it failed.

A tone set also waits 60 seconds after a match before it can alert again. Change
`cooldown_s` if that's too long.

## False alarms

See [Too many alerts](tuning.md#too-many-alerts).

## Nothing in Home Assistant

- **MQTT:** check that the MQTT integration is set up in Home Assistant, and that the
  ToneWatch target points at the broker's real address. In Docker, `localhost` means the
  ToneWatch container itself. See [Connect with MQTT](home-assistant.md#connect-with-mqtt).
- **Integration:** check the host, port `8099` and API token. After you rotate the token,
  Home Assistant asks for the new one.

## Check a recording

A recording of a real page is the best way to find out why it was missed. ToneWatch's own
call recordings won't work, because the tones are trimmed off. Record the page with your
scanner or another program and save it as a WAV file.

Open **Analyze** and upload the file, up to 20 MB and 10 minutes. You'll see each tone on a
timeline and any tone set that matched.

The command line shows more detail. With Docker, copy the file in and run the analyzer with
your live settings:

```sh
docker compose exec -T tonewatch sh -c 'cat > /tmp/page.wav' < page.wav
docker compose exec tonewatch tonewatch analyze /tmp/page.wav --config /data/config.yaml
```

Add `--discover` to list tones that match nothing, or `--json` for output a script can read.

### Read the results

Each row under `Segments` is one tone:

| Column | Meaning | Compare it with |
| --- | --- | --- |
| `freq_hz` | The measured frequency | `freq_hz` and `tol_pct` |
| `start_s`, `end_s` | Where the tone starts and ends | `min_s`, `max_s`, and `max_gap_s` between two rows |
| `purity` | How clean the tone is, from 0 to 1 | At least 0.6 is needed |
| `closed` | Whether the tone ended before the file did | |

- **A tone has no row:** it was too quiet, too noisy or outside 250 to 3000 Hz.
- **The rows are there but nothing is under `Detections`:** the frequency, length, order or
  gap doesn't fit the tone set.

## Get help

Look through the [open issues](https://github.com/JustBeanie/tonewatch/issues) or
[start a new one](https://github.com/JustBeanie/tonewatch/issues/new/choose). Include your
ToneWatch version, how you installed it and what you expected.

**Admin · Logs & support** can make a support bundle with passwords, addresses and
recordings left out. Look through it before you attach it. Never post your API token,
recordings or incident addresses.
