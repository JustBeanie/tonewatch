---
title: ToneWatch
hide:
  - navigation
  - toc
hero:
  title: Tone<span>Watch</span>
  text: <strong>Two-tone radio paging</strong> ToneWatch listens to your radio channel, records the dispatch after a page, and alerts your phone or Home Assistant.
  size: [1942, 809]
  layers: # docs/assets/alpine.css cuts out the ridges
    - assets/ridges.webp
    - assets/ridges.webp
    - assets/ridges.webp
    - assets/tower.webp
  actions:
    - label: Get started
      url: start/
    - label: Choose your install
      url: "#choose-your-install"
---

![How ToneWatch works. Listen to a sound card, RTL-SDR, network stream or WAV file. Detect the tones you configure. Record the dispatch that follows. Send an alert.](assets/how-it-works.svg)

New here? [Get started](start.md) walks you from an empty machine to a test alert.
If a term is unfamiliar, check the [glossary](glossary.md).

!!! warning "Keep your primary pager"
    ToneWatch is a supplemental notification tool, not a certified primary
    alerting system. Recording or rebroadcasting radio traffic may be regulated
    where you live. You are responsible for following the rules that apply to you.

## Choose your install

| You have | Use | Good to know |
| --- | --- | --- |
| A Linux server or NAS with Docker | [Docker](install/docker.md) | The best-tested way to run ToneWatch. |
| A Raspberry Pi | [Raspberry Pi](install/raspberry-pi.md) | Needs a 64-bit system. |
| Home Assistant OS | [Home Assistant app](install/home-assistant-addon.md) | Installs from the app store, with no sign-in to set up. |
| A Windows PC | [Windows](windows.md) | Runs as a Windows service, without Docker. |

## Find what you need

| I want to | Read |
| --- | --- |
| Work out which tones my department uses | [Find tone frequencies](guide/finding-frequencies.md) |
| Bring over an existing `tones.cfg` | [Import tones.cfg](guide/importing-tones-cfg.md) |
| Get alerts on my phone, by email or in chat | [Phones, email and chat](guide/apprise.md) |
| Run Home Assistant automations from a page | [Home Assistant](guide/home-assistant.md) |
| Stop overnight alerts, or send them to someone else | [Quiet hours and routing](guide/alert-routing.md) |
| Fix missed pages or false alarms | [Troubleshooting](guide/troubleshooting.md) |
| Back up, restore or rotate the token | [Administration](guide/admin.md) |
