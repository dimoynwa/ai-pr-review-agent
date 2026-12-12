"""Secret masking contract (FR-9, NFR-4, AC-11). Offline; no services needed."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.masking import main, mask_secrets

FIXTURE = Path(__file__).with_name("fixtures") / "secrets.diff"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


def _key_body(text: str) -> list[str]:
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if "BEGIN RSA PRIVATE KEY" in line)
    end = next(i for i, line in enumerate(lines) if "END RSA PRIVATE KEY" in line)
    return lines[start + 1 : end]


# --- AC-11: the fixture diff ------------------------------------------------


def test_fixture_secrets_are_masked_and_ordinary_code_is_unchanged() -> None:
    original = FIXTURE.read_text(encoding="utf-8")
    masked = mask_secrets(original)

    assert AWS_KEY not in masked and AWS_SECRET not in masked
    for line in _key_body(original):
        assert line[1:] not in masked
    assert '+AWS_ACCESS_KEY_ID = "[MASKED:aws_access_key]"' in masked
    assert '+aws_secret_access_key = "[MASKED:secret]"' in masked
    assert set(_key_body(masked)) == {"+[MASKED:private_key]"}

    # Every other line is byte-for-byte the same, and the diff shape is kept.
    secret_lines = {i for i, line in enumerate(original.splitlines())
                    if AWS_KEY in line or AWS_SECRET in line or line in _key_body(original)}
    original_lines, masked_lines = original.splitlines(), masked.splitlines()
    assert len(masked_lines) == len(original_lines)
    for i, (before, after) in enumerate(zip(original_lines, masked_lines)):
        assert after[:1] == before[:1]
        if i not in secret_lines:
            assert after == before


def test_masking_is_idempotent() -> None:
    once = mask_secrets(FIXTURE.read_text(encoding="utf-8"))
    assert mask_secrets(once) == once


def test_cli_prints_the_masked_diff(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(FIXTURE)]) == 0
    out = capsys.readouterr().out
    assert "[MASKED:aws_access_key]" in out and "[MASKED:private_key]" in out
    assert AWS_KEY not in out


def test_cli_reports_a_missing_file(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["no/such/file.diff"]) == 1
    assert "cannot read" in capsys.readouterr().err


# --- private keys -----------------------------------------------------------


def test_truncated_private_key_is_masked_to_the_end() -> None:
    text = "+-----BEGIN OPENSSH PRIVATE KEY-----\n+b3BlbnNzaC1rZXktdjEAAAAA\n+QyNTUxOQAAACBhYmNk"
    assert mask_secrets(text) == (
        "+-----BEGIN OPENSSH PRIVATE KEY-----\n+[MASKED:private_key]\n+[MASKED:private_key]"
    )


def test_single_line_escaped_private_key_is_masked() -> None:
    text = '"key": "-----BEGIN PRIVATE KEY-----\\nMIIEvQIBADANBgkqhkiG9w0B\\n-----END PRIVATE KEY-----"'
    masked = mask_secrets(text)
    assert "MIIEvQIBADANBgkqhkiG9w0B" not in masked
    assert "[MASKED:private_key]" in masked


def test_public_key_and_certificate_are_left_alone() -> None:
    text = "-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQYIKoZIzj0D\n-----END PUBLIC KEY-----"
    assert mask_secrets(text) == text


# --- token shapes -----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind", "secret"),
    [
        ("key ASIAY34FZKBOKMUTVV7A here", "aws_access_key", "ASIAY34FZKBOKMUTVV7A"),
        ("ghp_" + "a1B2" * 9, "github_token", "ghp_" + "a1B2" * 9),
        ("glpat-AbCdEfGhIjKlMnOpQrSt", "gitlab_token", "glpat-AbCdEfGhIjKlMnOpQrSt"),
        ("sk-proj-Ab3dEf6hIj9lMn2pQr5t", "api_key", "sk-proj-Ab3dEf6hIj9lMn2pQr5t"),
        ("sk-ant-api03-Ab3dEf6hIj9lMn2pQr5t", "api_key", "sk-ant-api03-Ab3dEf6hIj9lMn2pQr5t"),
        ("xoxb-1234567890-abcdefghij", "slack_token", "xoxb-1234567890-abcdefghij"),
        ("AIza" + "Sy" + "B1c2D3e4F5g6H7i8J9k0L1m2N3o4P5q6R", "google_api_key",
         "AIzaSyB1c2D3e4F5g6H7i8J9k0L1m2N3o4P5q6R"),
        ("sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc", "stripe_key", "sk_live_4eC39HqLyjWDarjtT1zdp7dc"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
         "jwt", "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"),
        ("Authorization: Bearer abc.def-ghi_jkl", "bearer", "abc.def-ghi_jkl"),
        ("postgres://app:Pa55w0rd!x@db:5432/app", "url_password", "Pa55w0rd!x"),
    ],
)
def test_token_shapes_are_masked(text: str, kind: str, secret: str) -> None:
    masked = mask_secrets(text)
    assert secret not in masked
    assert f"[MASKED:{kind}]" in masked


def test_bearer_and_url_keep_their_context() -> None:
    assert mask_secrets("Bearer abcdefgh12345") == "Bearer [MASKED:bearer]"
    assert mask_secrets("https://bot:s3cr3t-pw@gitlab.example.com") == (
        "https://bot:[MASKED:url_password]@gitlab.example.com"
    )


# --- high-entropy assignments -----------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('password = "x7Kq9mPz2Lw"', 'password = "[MASKED:secret]"'),
        ("db_password: 'x7Kq9mPz2Lw'", "db_password: '[MASKED:secret]'"),
        ('{"client_secret": "x7Kq9mPz2Lw"}', '{"client_secret": "[MASKED:secret]"}'),
        ("API_TOKEN=x7Kq9mPz2Lw", "API_TOKEN=[MASKED:secret]"),
        ("api-key: x7Kq9mPz2Lw", "api-key: [MASKED:secret]"),
        ('self.token: str = "x7Kq9mPz2Lw"', 'self.token: str = "[MASKED:secret]"'),
        ("$apiKey => 'x7Kq9mPz2Lw',", "$apiKey => '[MASKED:secret]',"),
        ("+    PRIVATE_KEY := \"x7Kq9mPz2Lw\"", "+    PRIVATE_KEY := \"[MASKED:secret]\""),
    ],
)
def test_high_entropy_secret_assignments_are_masked(text: str, expected: str) -> None:
    assert mask_secrets(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        'password = "password"',  # low entropy
        'token = "short"',  # too short
        'token = os.environ["SERVICE_TOKEN"]',  # code reference
        "secret = settings.secret_key",
        "token = get_token()",
        'if token == "x7Kq9mPz2Lw":',  # comparison, not assignment
        'password_help = "Enter your password here"',  # prose
        'TOKEN = "${CI_JOB_TOKEN}"',  # variable reference
        'secret: "{{ vault_secret }}"',  # template
        "password = None",
        'author = "x7Kq9mPz2Lw"',  # not a secret-like name
        "def rotate_token(token: str) -> str:",
        '"token_url": "https://auth.example.com/oauth/token"',  # URL
        'secret_file = "/run/secrets/db_password"',  # path
        'tokenizer = AutoTokenizer.from_pretrained("bert-base-uncased")',
        "max_tokens = 1024",
    ],
)
def test_ordinary_code_is_unchanged(text: str) -> None:
    assert mask_secrets(text) == text
