# Docker

This is the best-tested way to run ToneWatch. The image works on amd64 and arm64
Linux. For a Raspberry Pi, read the [Pi guide](raspberry-pi.md) as well.

## Pick a compose file

Make a folder for ToneWatch, open a terminal in it, and download the file for your
audio source. Saving it as `compose.yml` keeps the later commands short.

=== "Network stream"

    ```sh
    curl -o compose.yml https://raw.githubusercontent.com/JustBeanie/tonewatch/main/docker/compose.stream.yml
    ```

=== "Sound card"

    ```sh
    curl -o compose.yml https://raw.githubusercontent.com/JustBeanie/tonewatch/main/docker/compose.soundcard.yml
    ```

    This file shares `/dev/snd` with the container and adds it to the `audio`
    group. The host needs a working ALSA input.

=== "RTL-SDR"

    ```sh
    curl -o compose.yml https://raw.githubusercontent.com/JustBeanie/tonewatch/main/docker/compose.rtlsdr.yml
    ```

    This file shares `/dev/bus/usb` with the container. First, stop the host from
    [claiming the dongle](#free-the-rtl-sdr-dongle).

!!! warning "Test hardware before you rely on it"
    Sound card and RTL-SDR access from the container hasn't been confirmed on
    every kind of hardware. A network stream is the safest way to start.

## Set a password and start

Create `compose.override.yml` in the same folder. Docker Compose reads it
automatically:

```yaml
services:
  tonewatch:
    environment:
      TONEWATCH_UI_PASSWORD: "choose-a-long-password"
```

Start ToneWatch:

```sh
docker compose up -d
```

Open <http://localhost:8099>, or your server's address on port `8099`, and sign in
with that password. Then follow [Get started](../start.md#3-add-a-source).

ToneWatch reads this setting only while no password is stored, and saves a hash of
it. To change the password later, use **Admin · Credentials**.

## The API token

Programs such as the Home Assistant integration sign in with an API token. Print it
with:

```sh
docker compose exec tonewatch tonewatch token show
```

Anyone with the token has full access, so treat it like a password.

## Add a sound card or RTL-SDR

!!! note "Use the command line for these in 0.7.0"
    In version 0.7.0 the **Sources** form can't save a sound card or an RTL-SDR.
    The commands below do the same job. Network streams work from the form.

Run these in the folder with your `compose.yml`. First, store the token for this
terminal window:

```sh
TOKEN=$(docker compose exec -T tonewatch cat /data/api_token)
```

=== "Sound card"

    List the inputs ToneWatch can see:

    ```sh
    docker compose exec tonewatch tonewatch devices
    ```

    Add one, with its name or number as `device`. `channel` can be `left`, `right`
    or `mix`:

    ```sh
    curl -X POST http://localhost:8099/api/sources \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
      -d '{"id": "scanner", "name": "Scanner", "type": "soundcard", "device": 0, "channel": "mix"}'
    ```

=== "RTL-SDR"

    Set `freq_hz` to your channel in hertz. This example is 154.430 MHz:

    ```sh
    curl -X POST http://localhost:8099/api/sources \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
      -d '{"id": "county-fire", "name": "County fire", "type": "rtlsdr", "freq_hz": 154430000}'
    ```

    You can also set `gain`, `ppm` (frequency correction) and `rtl_fm_squelch`.

The source appears on the **Sources** page. To remove one, replace `scanner` with
its ID:

```sh
curl -X DELETE http://localhost:8099/api/sources/scanner -H "Authorization: Bearer $TOKEN"
```

### Free the RTL-SDR dongle

Linux often treats an RTL-SDR as a TV tuner, which blocks ToneWatch. On the host,
turn that driver off and restart:

```sh
echo "blacklist dvb_usb_rtl28xxu" | sudo tee /etc/modprobe.d/blacklist-rtl-sdr.conf
sudo reboot
```

## Who can reach it

The compose files open port `8099` to your whole network. To allow only the machine
running ToneWatch, change the `ports` line in `compose.yml` to
`["127.0.0.1:8099:8099"]`.

Don't open the port to the internet. For access from outside, use a VPN or an HTTPS
reverse proxy.

## Update

[Make a backup](../guide/admin.md#backup-and-restore) first, then run:

```sh
docker compose pull
docker compose up -d
```

## Your data

Settings, the database and recordings live in the `tonewatch-data` volume, which
survives updates. **`docker compose down -v` deletes that volume**, so leave out
`-v` unless you want to erase everything.

ToneWatch removes recordings after 90 days, or sooner once they use 5 GiB. To change
that, add this under `environment` in `compose.override.yml` and run
`docker compose up -d`. This example keeps 30 days or 20 GiB:

```yaml
TONEWATCH_RETENTION: '{"max_age_days": 30, "max_total_bytes": 21474836480}'
```

## If something goes wrong

```sh
docker compose ps
docker compose logs --tail 100 tonewatch
```

Then see [Troubleshooting](../guide/troubleshooting.md).
