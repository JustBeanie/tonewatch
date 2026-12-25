# Raspberry Pi

ToneWatch runs on a Raspberry Pi through Docker.

## Before you start

- **Use a 64-bit system.** Run `uname -m`; it should print `aarch64`. If it prints
  `armv7l`, install the 64-bit version of Raspberry Pi OS first.
- **Install Docker** with the
  [official steps for Debian](https://docs.docker.com/engine/install/debian/).
  They include Docker Compose.
- **Have an audio input.** A Pi has no microphone or line input of its own, so a
  scanner needs a USB sound card. An RTL-SDR dongle or a network stream also works.

## Install

Follow the [Docker guide](docker.md) on the Pi. It has a compose file for each kind
of audio source.

## Connect a scanner

1. Run a cable from the scanner's headphone or line output to the USB sound card's
   input.
2. Check that the Pi sees the card:

    ```sh
    arecord -l
    ```

3. [Add it as a source](docker.md#add-a-sound-card-or-rtl-sdr).
4. Open **Spectrum** and turn up the scanner until the level moves clearly without
   staying near 0 dBFS, which means the audio is distorting.

## Use an RTL-SDR

[Free the dongle](docker.md#free-the-rtl-sdr-dongle) from the TV tuner driver, then
[add it as a source](docker.md#add-a-sound-card-or-rtl-sdr).

## Open it from another device

Find the Pi's address with `hostname -I`, then open `http://<address>:8099` on any
device on your network. [Who can reach it](docker.md#who-can-reach-it) explains how
to limit that.
