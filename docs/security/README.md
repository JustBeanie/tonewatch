# Security assurance

ToneWatch uses three complementary views:

- OWASP SAMM v2 measures the maturity of the software assurance process across
  five business functions and fifteen practices.
- OWASP DSOMM measures DevSecOps activities across the dimensions and levels in
  the pinned official data model listed in `dsomm/activities.yaml`.
- OWASP ASVS 5.0 Level 2 is the implementation-oriented requirements checklist
  for the API, authentication, WebSocket, file, webhook, and script-hook
  surfaces. It complements rather than replaces SAMM or DSOMM.

To re-assess, update the YAML evidence and status fields, preserve the source
version/SHA, and run `just security-scorecard`. The generator is deterministic.
Evidence is mandatory for every claimed SAMM level above zero and every
implemented DSOMM activity. Repository paths must exist; URLs are accepted as
external evidence links. Planned work is scored as planned/zero and belongs in
`gaps.md` until it exists.

## S6 review

[`s6-ha-review.md`](s6-ha-review.md) records the S6 review. It covers the Home
Assistant integration and add-on, at the commits it names, and the v0.7.0
archive, Apprise, and transcription egress paths. It also lists the integration
and add-on findings that belong to those repositories. Each in-repository finding
has a regression test. Results for the other repositories live in that file, not
in `asvs/checklist.csv`, because checklist evidence must point into this
repository. The open integration findings are tracked as TM-058 to TM-060 and
appear in `gaps.md`. The add-on's USB and media access is accepted as AR-008, and
the Apprise DNS window as AR-007.
