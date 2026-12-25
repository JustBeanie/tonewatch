# Discovered tones

ToneWatch keeps a list of tone patterns it heard that don't match any of your tone
sets. It's the easiest way to add a department when you don't know its tones. This is
on by default.

## Turn a discovery into a tone set

1. Open **Discovered tones**. Each entry shows the frequencies, lengths, source, how
   often it was heard and when it was last heard.
2. Play the clip, if there is one, to find out who was paged.
3. Select **Create tone set**, check the values, name it and save.
4. [Link it to an alert target](../start.md#5-add-an-alert).

Not every entry is a page. Radio equipment and station IDs make tones too. Select
**Dismiss** to hide one you don't want. You can filter the list by `new`, `dismissed`
or `promoted`; promoted entries became tone sets.

!!! tip
    An entry heard several times with nearly the same frequencies is more likely to be
    a real page than one heard once.

## Settings

These are in the `discovery` section of the configuration. You can also turn discovery
off for one source with `discovery_enabled: false`.

| Setting | Default | Meaning |
| --- | ---: | --- |
| `enabled` | `true` | Collect unmatched tones. |
| `clip` | `true` | Save a short audio clip with each one. |
| `min_segment_s` | `0.3` | Shortest tone to collect, in seconds. |
| `max_segment_s` | `3.0` | Longest tone to collect, in seconds. |
| `max_gap_s` | `0.5` | Longest silence allowed between tones in one pattern. |
| `tol_pct` | `1.5` | How close two patterns must be to count as the same, in percent. |

**A page is skipped if any of its tones is longer than `max_segment_s`.** Tone B often
lasts about three seconds, right at the limit, so `6` is a safer value. The most you can set
is `10`. [Edit the configuration](admin.md#edit-the-configuration-file) to change it.

To look for unmatched tones in a WAV file, see
[Use a recording](finding-frequencies.md#use-a-recording).
