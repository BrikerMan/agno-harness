"""Pure-Python secret redaction and dotenv filtering utilities for ``agno_harness.sandbox``."""

from __future__ import annotations

import base64
import math
import re
from collections import Counter
from collections.abc import Collection, Iterable
from urllib.parse import quote, quote_plus

DEFAULT_REDACTION_PLACEHOLDER = "[REDACTED]"
MIN_EXPLICIT_SECRET_LENGTH = 4
MIN_ENCODED_SECRET_LENGTH = 8
MIN_HARVESTED_SECRET_LENGTH = 8

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PEM_TRUNCATED_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+$")

_AUTH_HEADER_RE = re.compile(
    r"""(["']?Authorization["']?\s*[:=]\s*["']?(?:Bearer|Basic)\s+)([A-Za-z0-9._~+/=-]{8,})""",
    re.IGNORECASE,
)
_STANDALONE_BEARER_RE = re.compile(
    r"""(\bBearer\s+)([A-Za-z0-9._~+/=-]{16,})""",
    re.IGNORECASE,
)

_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    # OpenAI / Anthropic / Stripe style sk-... keys (incl. sk-proj- / sk-ant- / sk-live- / sk-test-)
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-|svcacct-)?[A-Za-z0-9_-]{16,}\b"),
    # GitHub classic & fine-grained personal access tokens
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    # AWS access key IDs
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Slack tokens
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)

_SECRET_ASSIGNMENT_RE = re.compile(
    r"""(["']?(?:[A-Za-z0-9_.-]*(?:api[_-]?key|secret|token|password|passwd|pwd|private[_-]?key|access[_-]?key|auth[_-]?key|client[_-]?secret))["']?\s*[:=]\s*["']?)([^\s"'`,;}\]]{8,})""",
    re.IGNORECASE,
)

_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_TRIVIAL_VALUES: frozenset[str] = frozenset(
    {
        "true",
        "false",
        "yes",
        "no",
        "on",
        "off",
        "enabled",
        "disabled",
        "none",
        "null",
        "nil",
        "undefined",
        "nan",
        "placeholder",
        "changeme",
        "change_me",
        "change-me",
        "replace_me",
        "replace-me",
        "example",
        "example_key",
        "example_value",
        "example_secret",
        "example_token",
        "dummy",
        "sample",
        "todo",
        "fixme",
        "your_api_key",
        "your-api-key",
        "your_key_here",
        "your-key-here",
        "your_secret",
        "your-secret",
        "your_secret_here",
        "your-secret-here",
        "your_token",
        "your-token",
        "your_token_here",
        "your-token-here",
        "your_password",
        "your-password",
        "your_password_here",
        "your-password-here",
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "development",
        "production",
        "staging",
        "[redacted]",
        "<redacted>",
        "redacted",
    }
)
_TRIVIAL_PREFIXES: tuple[str, ...] = (
    "your_",
    "your-",
    "replace_",
    "replace-",
    "changeme",
    "placeholder",
    "openshell:resolve:",
)
_CODE_EXPR_PREFIXES: tuple[str, ...] = (
    "os.",
    "sys.",
    "self.",
    "env.",
    "config.",
    "settings.",
    "/sandbox/",
    "/tmp/",
    "/usr/",
    "/opt/",
    "/etc/",
    "./",
    "../",
)

_DOTENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_DOUBLE_QUOTE_UNESCAPES: dict[str, str] = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "\\": "\\",
}


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    length = len(text)
    counts = Counter(text)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def is_trivial_secret_value(value: str) -> bool:
    """Return True when ``value`` is a trivial boolean, number, or placeholder."""
    stripped = value.strip()
    if not stripped:
        return True
    lower = stripped.lower()
    if lower in _TRIVIAL_VALUES:
        return True
    if any(lower.startswith(prefix) for prefix in _TRIVIAL_PREFIXES):
        return True
    if stripped.startswith("<") and stripped.endswith(">"):
        return True
    if _NUMERIC_RE.match(stripped):
        return True
    # Repeated single character (e.g. "xxxxxxxx", "********", "00000000")
    return len(set(stripped)) <= 1


def is_nontrivial_secret(value: str, *, min_length: int = MIN_HARVESTED_SECRET_LENGTH) -> bool:
    """Return True when ``value`` is long enough and non-trivial to harvest for redaction."""
    if len(value) < min_length:
        return False
    return not is_trivial_secret_value(value)


def _is_high_entropy_secret(value: str) -> bool:
    if len(value) < MIN_HARVESTED_SECRET_LENGTH:
        return False
    if is_trivial_secret_value(value):
        return False
    if value.startswith(_CODE_EXPR_PREFIXES):
        return False
    if "(" in value and ")" in value:
        return False
    has_lower = any("a" <= ch <= "z" for ch in value)
    has_upper = any("A" <= ch <= "Z" for ch in value)
    has_digit = any("0" <= ch <= "9" for ch in value)
    has_symbol = any(not ch.isalnum() for ch in value)
    char_classes = int(has_lower) + int(has_upper) + int(has_digit) + int(has_symbol)
    entropy = _shannon_entropy(value)
    if char_classes >= 2 and entropy >= 2.5:
        return True
    return len(value) >= 16 and entropy >= 3.0


def _parse_dotenv_raw_value(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value[0] == "'":
        end = value.find("'", 1)
        if end != -1:
            return value[1:end]
        return value[1:]
    if value[0] == '"':
        chars: list[str] = []
        idx = 1
        while idx < len(value):
            ch = value[idx]
            if ch == "\\" and idx + 1 < len(value):
                nxt = value[idx + 1]
                chars.append(_DOUBLE_QUOTE_UNESCAPES.get(nxt, nxt))
                idx += 2
                continue
            if ch == '"':
                break
            chars.append(ch)
            idx += 1
        return "".join(chars)

    # Unquoted value: strip trailing inline comment preceded by whitespace
    for idx, ch in enumerate(value):
        if ch == "#" and idx > 0 and value[idx - 1].isspace():
            return value[:idx].rstrip()
    return value


def parse_dotenv_entries(content: str) -> list[tuple[str, str]]:
    """Parse ``KEY=VALUE`` pairs from dotenv text without external dependencies.

    Duplicate keys preserve their final value (standard dotenv semantics) while
    keeping last-definition order deterministic.
    """
    ordered: dict[str, str] = {}
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _DOTENV_LINE_RE.match(line)
        if not match:
            continue
        key, raw_val = match.group(1), match.group(2)
        ordered[key] = _parse_dotenv_raw_value(raw_val)
    return list(ordered.items())


def _format_dotenv_value(value: str) -> str:
    needs_quotes = (
        not value
        or value != value.strip()
        or any(ch in value for ch in (" ", "\t", "\n", "\r", "#", '"', "'", "$", "\\"))
    )
    if not needs_quotes:
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def filter_dotenv_content(
    content: str,
    allowed_keys: Collection[str],
) -> tuple[str, list[tuple[str, str]]]:
    """Synthesize a clean ``.env`` document containing ONLY ``allowed_keys``."""
    allow_set = set(allowed_keys)
    kept = [(k, v) for k, v in parse_dotenv_entries(content) if k in allow_set]
    if not kept:
        return "", []
    rendered = "\n".join(f"{k}={_format_dotenv_value(v)}" for k, v in kept) + "\n"
    return rendered, kept


def harvest_dotenv_secrets(
    content: str,
    *,
    allowed_keys: Collection[str] | None = None,
) -> set[str]:
    """Extract non-trivial secret values (length >= 8) from dotenv text."""
    entries = parse_dotenv_entries(content)
    if allowed_keys is not None:
        allow_set = set(allowed_keys)
        entries = [(k, v) for k, v in entries if k in allow_set]
    return {v for _k, v in entries if is_nontrivial_secret(v)}


def _expand_secret_variants(secret: str) -> set[str]:
    """Generate raw, Base64 (std/urlsafe, padded/unpadded), and URL-encoded needles."""
    needles: set[str] = {secret}
    if len(secret) < MIN_ENCODED_SECRET_LENGTH:
        return needles

    raw_bytes = secret.encode("utf-8")
    b64_std = base64.b64encode(raw_bytes).decode("ascii")
    b64_url = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    for candidate in (
        b64_std,
        b64_std.rstrip("="),
        b64_url,
        b64_url.rstrip("="),
        quote(secret, safe=""),
        quote(secret),
        quote_plus(secret),
    ):
        if len(candidate) >= MIN_ENCODED_SECRET_LENGTH:
            needles.add(candidate)
    return needles


class SecretRedactor:
    """Pure-Python secret redactor for sandbox outputs, errors, and text deliverables.

    Combines:
    1. Built-in high-precision patterns (PEM private keys, ``Authorization``
       Bearer/Basic tokens, ``sk-...`` keys, GitHub/AWS/Slack tokens, and
       high-entropy secret/token/api_key/password assignments).
    2. Explicit literal secrets passed at construction or via :meth:`add_secrets`.
    3. Auto-harvested non-trivial values from synced ``.env*`` files.
    4. Base64 (standard + urlsafe, padded + stripped-padding) and URL-encoded
       (``quote`` + ``quote_plus``) variants of known secrets of length >= 8.
    """

    def __init__(
        self,
        secrets: Iterable[str] = (),
        *,
        placeholder: str = DEFAULT_REDACTION_PLACEHOLDER,
    ) -> None:
        self.placeholder = placeholder
        self._explicit_secrets: set[str] = set()
        self._harvested_secrets: set[str] = set()
        self._needles: tuple[str, ...] = ()
        self.add_secrets(secrets)

    def add_secrets(self, secrets: Iterable[str]) -> None:
        """Register additional explicit secret literals."""
        changed = False
        for secret in secrets:
            if (
                isinstance(secret, str)
                and len(secret) >= MIN_EXPLICIT_SECRET_LENGTH
                and secret not in self._explicit_secrets
            ):
                self._explicit_secrets.add(secret)
                changed = True
        if changed:
            self._rebuild_needles()

    def set_harvested_secrets(self, secrets: Iterable[str]) -> None:
        """Replace auto-harvested dotenv secret values cleanly without altering explicit secrets."""
        cleaned = {
            s
            for s in secrets
            if isinstance(s, str)
            and is_nontrivial_secret(s, min_length=MIN_HARVESTED_SECRET_LENGTH)
        }
        if cleaned != self._harvested_secrets:
            self._harvested_secrets = cleaned
            self._rebuild_needles()

    @property
    def known_secrets(self) -> frozenset[str]:
        """Union of explicit and currently harvested secret values."""
        return frozenset(self._explicit_secrets | self._harvested_secrets)

    def _rebuild_needles(self) -> None:
        needles: set[str] = set()
        for secret in self._explicit_secrets | self._harvested_secrets:
            needles.update(_expand_secret_variants(secret))
        # Longest-first prevents shorter substrings (e.g. unpadded base64) from
        # partially replacing longer needles (e.g. padded base64).
        self._needles = tuple(sorted(needles, key=len, reverse=True))

    def _redact_assignment(self, match: re.Match[str]) -> str:
        prefix, val = match.group(1), match.group(2)
        if _is_high_entropy_secret(val):
            return f"{prefix}{self.placeholder}"
        return match.group(0)

    def redact(self, text: str) -> str:
        """Return ``text`` with all detected secrets replaced by :attr:`placeholder`."""
        if not text:
            return text

        out = _PEM_PRIVATE_KEY_RE.sub(self.placeholder, text)
        out = _PEM_TRUNCATED_KEY_RE.sub(self.placeholder, out)

        for needle in self._needles:
            if needle in out:
                out = out.replace(needle, self.placeholder)

        out = _AUTH_HEADER_RE.sub(rf"\g<1>{self.placeholder}", out)
        out = _STANDALONE_BEARER_RE.sub(rf"\g<1>{self.placeholder}", out)

        for pattern in _TOKEN_PATTERNS:
            out = pattern.sub(self.placeholder, out)

        out = _SECRET_ASSIGNMENT_RE.sub(self._redact_assignment, out)
        return out


__all__ = [
    "DEFAULT_REDACTION_PLACEHOLDER",
    "SecretRedactor",
    "filter_dotenv_content",
    "harvest_dotenv_secrets",
    "is_nontrivial_secret",
    "is_trivial_secret_value",
    "parse_dotenv_entries",
]
