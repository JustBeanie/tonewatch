---
hide:
  - navigation
  - toc
hero:
  title: Get an alert when your pager tones drop
  text: >-
    ToneWatch listens to radio audio, spots the tones you choose, records the
    call that follows, and tells you about it.
  image: assets/logo.svg
  alt: The ToneWatch waveform logo
  actions:
    - label: Install with Docker
      url: install/docker/
    - label: Find your tones
      url: guide/finding-frequencies/
---

ToneWatch listens to radio audio, detects configured tone sequences, records the
dispatch that follows, and sends notifications through MQTT, webhooks, or an
optional local script. It can use a sound card, a network stream, an RTL-SDR
source, or a WAV file.

ToneWatch is a supplemental notification tool, not a certified primary alerting
system. Recording or rebroadcasting radio traffic may be regulated where you
live; you are responsible for complying with the rules that apply to you.

## Choose a path

- [Install with Docker](install/docker.md), or use the [Raspberry Pi guide](install/raspberry-pi.md).
- [Install the native Windows build](windows.md).
- [Find tone frequencies](guide/finding-frequencies.md) and create a tone set.
- [Tune detection](guide/tuning.md) when pages are missed or false positives occur.
- [Troubleshoot a recording](guide/troubleshooting.md) with the analyzer.
- [Import a `tones.cfg` file](guide/importing-tones-cfg.md).
- [Connect Home Assistant](guide/home-assistant.md) with MQTT discovery or the
  [ToneWatch integration](https://github.com/JustBeanie/ha-tonewatch). The
  add-on is [coming soon](install/home-assistant-addon.md).
