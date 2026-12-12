"""Mask secrets in text before it goes to an LLM or embedding API (FR-9, NFR-4).

:func:`mask_secrets` replaces, in this order:

1. PEM private key bodies (``-----BEGIN ... PRIVATE KEY-----`` up to its END
   line, or to the end of the text when the END line is cut off);
2. well-known key and token shapes (AWS access keys, GitHub, GitLab, OpenAI and
   Anthropic, Slack, Google API keys, Stripe live keys, JWTs, Bearer tokens,
   passwords inside URLs);
3. high-entropy literal values assigned to names like ``password``, ``secret``,
   ``token`` or ``api_key`` (Python, JSON, YAML, ``.env`` and similar syntax).

Each secret becomes ``[MASKED:<kind>]``. Line structure is preserved: the
number of lines and every line's first character (the ``+``/``-``/space diff
marker) stay the same, so diff positions still match. Masking is idempotent.

Residual risk: secret formats not listed here, and low-entropy passwords.

Manual check::

    uv run python -m app.masking tests/fixtures/secrets.diff
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

_PRIVATE_KEY = re.compile(
    r"(?P<begin>-----BEGIN[A-Z ]*PRIVATE KEY-----)"
    r"(?P<body>.*?)"
    r"(?P<end>-----END[A-Z ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
# Keep a leading diff marker and indentation; mask the rest of the line.
_KEY_LINE = re.compile(r"^(?P<keep>[+\- ]?+\s*+)(?P<secret>\S.*?)(?P<tail>\s*)$")

# (kind, pattern). A ``keep`` group, when present, is left in place.
_TOKENS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("gitlab_token", re.compile(r"\bgl(?:pat|dt|rt|ptt|cbt|soat)-[A-Za-z0-9_-]{20,}")),
    ("api_key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("stripe_key", re.compile(r"\b[rs]k_live_[0-9A-Za-z]{24,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("bearer", re.compile(r"(?P<keep>\bBearer\s+)(?!\[MASKED:)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)),
    ("url_password", re.compile(r"(?P<keep>://[^/\s:@]+:)(?!\[MASKED:)[^/\s@]+(?=@)")),
)

_SECRET_NAME = (
    r"password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key"
    r"|private[_-]?key|credentials?"
)
_ASSIGNMENT = re.compile(
    rf"""
    (?P<name>["']?[\w.-]*(?:{_SECRET_NAME})[\w.-]*["']?)
    (?P<sep>\s*(?::\s*[\w\[\]|., ]+?\s*)?(?:=>|:=|=(?!=)|:)\s*)
    (?P<value>"[^"\n]*"|'[^'\n]*'|[^\s'"\#,;()\[\]{{}}]+)
    """,
    re.IGNORECASE | re.VERBOSE,
)
_CODE_REFERENCE = re.compile(r"[A-Za-z_][A-Za-z_.]*")  # os.environ, settings.token, None
_MIN_LENGTH = 8
_MIN_ENTROPY = 3.0  # bits per character


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def _looks_secret(value: str, quoted: bool) -> bool:
    if "[MASKED:" in value or len(value) < _MIN_LENGTH or any(c.isspace() for c in value):
        return False
    if value.startswith(("$", "{", "%(", "<")):  # ${VAR}, {{ var }}, %(var)s, <placeholder>
        return False
    # URLs (credentials inside them are caught by url_password) and file paths.
    if "://" in value or value.startswith(("/", "./", "../", "~/")):
        return False
    if not quoted and _CODE_REFERENCE.fullmatch(value):
        return False
    return _entropy(value) >= _MIN_ENTROPY


def _mask_private_key(match: re.Match[str]) -> str:
    body = "\n".join(
        _KEY_LINE.sub(r"\g<keep>[MASKED:private_key]\g<tail>", line)
        if "[MASKED:" not in line
        else line
        for line in match["body"].split("\n")
    )
    return match["begin"] + body + match["end"]


def _mask_assignment(match: re.Match[str]) -> str:
    value = match["value"]
    quoted = value[:1] in "\"'" and len(value) >= 2
    inner = value[1:-1] if quoted else value
    if not _looks_secret(inner, quoted):
        return match[0]
    masked = f"{value[0]}[MASKED:secret]{value[-1]}" if quoted else "[MASKED:secret]"
    return match["name"] + match["sep"] + masked


def mask_secrets(text: str) -> str:
    """Return ``text`` with recognizable secrets replaced by ``[MASKED:<kind>]``."""
    text = _PRIVATE_KEY.sub(_mask_private_key, text)
    for kind, pattern in _TOKENS:
        text = pattern.sub(
            lambda m, kind=kind: (m.groupdict().get("keep") or "") + f"[MASKED:{kind}]",
            text,
        )
    return _ASSIGNMENT.sub(_mask_assignment, text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.masking", description=__doc__.splitlines()[0]
    )
    parser.add_argument("path", type=Path, help="file to mask, e.g. a diff")
    args = parser.parse_args(argv)
    try:
        text = args.path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read {args.path}: {exc.strerror}", file=sys.stderr)
        return 1
    sys.stdout.write(mask_secrets(text))
    return 0


if __name__ == "__main__":
    sys.exit(main())
