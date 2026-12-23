---
hide:
  - navigation
  - toc
---

<!-- markdownlint-disable MD013 MD033 -- the banner and buttons need HTML -->
<h1 class="masthead"><img src="assets/tonewatch.webp" alt="ToneWatch — Two-tone radio paging" width="1942" height="809"></h1>

ToneWatch listens for two-tone and long-tone pages, records the dispatch that
follows, and sends you an alert. Connect a sound card, network stream, or
RTL-SDR receiver, or try a WAV file.

<p class="routes" markdown="1">

[Install with Docker](install/docker.md){ .md-button .md-button--primary }
[Find your tones](guide/finding-frequencies.md){ .md-button }

</p>

ToneWatch is a supplemental notification tool, not a certified primary alerting
system. Recording or rebroadcasting radio traffic may be regulated where you
live; you are responsible for complying with the rules that apply to you.

## More ways to install

- [Set up a Raspberry Pi](install/raspberry-pi.md).
- [Install the native Windows build](windows.md).
- Check [Home Assistant add-on availability](install/home-assistant-addon.md).

## Configure your receiver

- [Tune detection](guide/tuning.md) when pages are missed or false positives occur.
- [Troubleshoot a recording](guide/troubleshooting.md) with the analyzer.
- [Import a `tones.cfg` file](guide/importing-tones-cfg.md).
- [Connect Home Assistant](guide/home-assistant.md) with MQTT discovery or the
  [ToneWatch integration](https://github.com/JustBeanie/ha-tonewatch).
