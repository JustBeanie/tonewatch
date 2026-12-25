# Glossary

| Term | Meaning |
| --- | --- |
| Agency | The department or service a tone set belongs to, such as a fire station. |
| Alert target | A place ToneWatch sends alerts, such as a phone, MQTT broker or webhook. |
| Apprise | A library ToneWatch uses to reach phones, email and chat apps. |
| CAD | Computer-aided dispatch: the system that records incidents and their addresses. |
| Call | One page and the recording that follows it. |
| Cooldown | The time after a match when the same tone set can't alert again. |
| dBFS | Audio level compared with the loudest possible signal. 0 is the maximum, and quieter audio is more negative. |
| Discovered tone | A tone pattern ToneWatch heard that doesn't match any of your tone sets. |
| Drill | A test that plays a tone set into a source and sends real alerts marked as a drill. |
| Long tone | A page that uses one tone held for several seconds. |
| MQTT | A messaging system that Home Assistant and many other tools use. |
| Phase | The stage of a call an alert is about. `pre_alert` is sent when the tones match, and `recording_ready` when the recording is saved. |
| Purity | How much of the sound is a single clean tone, from 0 to 1. Voice and static score low. |
| RTL-SDR | An inexpensive USB radio receiver. |
| Source | Where ToneWatch listens: a sound card, stream, RTL-SDR or WAV file. |
| Squelch | A level gate that decides whether a channel counts as active. It never blocks tone detection. |
| Tolerance | How far a tone may drift from its frequency and still match, as a percent. |
| Tone set | The tones, order and lengths that identify one department's page. |
| Two-tone page | A page made of two tones in a row, often called tone A and tone B. |
