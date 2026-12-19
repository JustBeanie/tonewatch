"""Pure Apprise URL policy and plain-string notification templates.

This module has no Apprise or configuration imports so the configuration models can
validate Apprise targets without loading the notification plugins.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl

# Schemes accepted without a per-target opt-in. Each one either talks to a fixed vendor
# endpoint over HTTPS or uses TLS to a host named in the URL, which the SSRF policy checks.
DEFAULT_SCHEMES = frozenset(
    {
        "discord",
        "gotifys",
        "jsons",
        "mailtos",
        "matrixs",
        "ntfys",
        "pover",
        "slack",
        "tgram",
    }
)
# Never accepted, even with an opt-in: they read local files instead of sending a message.
FORBIDDEN_SCHEMES = frozenset({"file"})
# URL arguments that make an Apprise plugin read a local file (PGP keys, attachments).
LOCAL_FILE_ARGUMENTS = frozenset({"attach", "pgp", "pgppub", "pgpprv"})
# Vendor services whose endpoint is a constant inside Apprise; the URL "host" is a token.
FIXED_ENDPOINT_SCHEMES = frozenset({"discord", "pover", "slack", "tgram"})

PLACEHOLDERS = frozenset(
    {
        "agency",
        "agency_short",
        "call_id",
        "call_id_short",
        "cross_streets",
        "date",
        "detected_at",
        "incident_address",
        "incident_id",
        "incident_type",
        "municipality",
        "phase",
        "recording_link",
        "source",
        "time",
        "tone_set",
        "transcript",
    }
)
DEFAULT_TITLE_TEMPLATE = "ToneWatch: {agency_short} {tone_set}"
DEFAULT_PRE_ALERT_TEMPLATE = "{agency} {tone_set} paged at {time} on {source}."
DEFAULT_FINAL_TEMPLATE = "{agency} {tone_set} call from {time}: {phase}."
DEFAULT_ENRICHED_TEMPLATE = "{incident_type} at {incident_address} ({agency}, {time})."
DEFAULT_TRANSCRIBED_TEMPLATE = "{agency} {tone_set} at {time}: {transcript}"

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]{0,31}$")
_FIELD = re.compile(r"\{([^{}]*)\}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_MAX_VALUE_CHARS = 500


class ApprisePolicyError(ValueError):
    """An Apprise URL or template violates the configured policy."""


def url_scheme(url: str) -> str:
    """Return the lower-case scheme of an Apprise URL, or raise when it has none."""
    scheme, separator, _rest = url.partition("://")
    scheme = scheme.casefold()
    if not separator or not _SCHEME.fullmatch(scheme):
        raise ApprisePolicyError("Apprise URL needs a scheme such as ntfys://")
    return scheme


def check_url(url: str, extra_schemes: frozenset[str] | set[str] = frozenset()) -> str:
    """Validate one URL against the scheme allowlist and local-file rules."""
    scheme = url_scheme(url)
    if scheme in FORBIDDEN_SCHEMES:
        raise ApprisePolicyError(f"Apprise scheme {scheme}:// is never allowed")
    if scheme not in DEFAULT_SCHEMES and scheme not in extra_schemes:
        raise ApprisePolicyError(
            f"Apprise scheme {scheme}:// is not allowed by default; add it to extra_schemes"
        )
    _head, _separator, query = url.partition("?")
    for key, _value in parse_qsl(query, keep_blank_values=True):
        if key.casefold().strip(" +-:") in LOCAL_FILE_ARGUMENTS:
            raise ApprisePolicyError(f"Apprise URL argument {key!r} reads local files")
    return scheme


def check_extra_scheme(scheme: str) -> str:
    """Validate one opt-in scheme name."""
    normalized = scheme.casefold()
    if not _SCHEME.fullmatch(normalized):
        raise ApprisePolicyError(f"invalid Apprise scheme name: {scheme!r}")
    if normalized in FORBIDDEN_SCHEMES:
        raise ApprisePolicyError(f"Apprise scheme {normalized}:// is never allowed")
    return normalized


def check_template(template: str) -> str:
    """Reject any brace field that is not a known, plain placeholder name."""
    for match in _FIELD.finditer(template):
        if match.group(1) not in PLACEHOLDERS:
            raise ApprisePolicyError(f"unsupported Apprise placeholder: {match.group(0)}")
    return template


def clean_value(value: object) -> str:
    """Return a bounded single-line string without control characters."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = ", ".join(clean_value(item) for item in value)
    return " ".join(_CONTROL.sub(" ", str(value)).split())[:_MAX_VALUE_CHARS]


def render(template: str, values: dict[str, str]) -> str:
    """Substitute known placeholders by plain lookup; never evaluate expressions.

    Unknown fields stay literal and missing known fields become empty strings, so a
    value such as ``{tone_set.__class__}`` can never reach attribute access.
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in PLACEHOLDERS:
            return match.group(0)
        return values.get(name, "")

    text = _FIELD.sub(replace, template)
    return "\n".join(" ".join(line.split()) for line in _CONTROL.sub(" ", text).splitlines())
