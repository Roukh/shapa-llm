"""The masker: memory records keep prose, tool output (strict) loses every secret shape. All values are synthetic."""

import pytest

from shapa import redact

JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.fakepayloadfakepayloadfakepayload.fakesigfakesigfakesigfakesig"
ANTHROPIC = "sk-ant-FAKEFAKEFAKEFAKEFAKEFAKE12345"
GITHUB = "ghp_FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE12"

STRICT_CASES = [
    f"auth header: {JWT}",
    f"key={ANTHROPIC}",
    f"gh token {GITHUB}",
    "Authorization: Bearer abcDEF123456789.ghiJKL-token_value",
    "SLACK=xox" + "b-111111111-222222222-abcdefghijklmnop",
    "aws key AKIA" + "ABCDEFGHIJKLMNOP",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIBFAKEFAKEFAKEFAKE\n-----END RSA PRIVATE KEY-----",
    "stripe sk_" + "live_abcdefghijklmnopqrst",
    "whsec" + "_abcdefghijklmnopqrst",
    "CLERK_SECRET_KEY=sk_" + "live_abcdefghijklmnopqrstuvwx",
    "resend key re_abcdefghijklmnopqrstuv",
    "DB_PASSWORD=supersecretvalue123",
    "API_TOKEN: supersecretvalue456",
    "twilio AC" + "0123456789abcdef" * 2,
]


@pytest.mark.parametrize("text", STRICT_CASES)
def test_strict_masks_every_secret_shape(text):
    out = redact.redact(text, strict=True)
    assert "[REDACTED" in out, text


def test_a_database_url_keeps_the_user_and_host_and_loses_the_password():
    out = redact.redact("DATABASE_URL=postgres://myuser:supersecretpw@db.example.com:5432/postgres", strict=True)
    assert "myuser" in out and "db.example.com" in out and "supersecretpw" not in out


def test_a_connection_string_in_free_text_loses_its_password_only():
    out = redact.redact("Connection string: Server=db.example.com;Database=postgres;Password=NotInAnyEnvFile!9x;Port=5432;",
                        strict=True)
    assert "NotInAnyEnvFile!9x" not in out and "db.example.com" in out and "5432" in out


def test_a_hash_character_inside_a_password_does_not_end_the_match():
    assert "Tr0ub4dor#ZZ" not in redact.redact("postgres://dbuser:Tr0ub4dor#ZZ@db.example.com:5432/postgres", strict=True)
    out = redact.redact("DB_PASSWORD=Tr0ub4dor#ZZ99", strict=True)
    assert "ZZ99" not in out and "Tr0ub4dor" not in out


@pytest.mark.parametrize("text", [
    ANTHROPIC.upper().replace("SK-ANT-", "sk-ant-"), f"  {ANTHROPIC}  ", f"({ANTHROPIC})", f"{ANTHROPIC}/",
    f"?key={ANTHROPIC}&other=1",
])
def test_a_key_is_masked_whatever_surrounds_it(text):
    assert ANTHROPIC not in redact.redact(text, strict=True)


def test_ordinary_text_is_left_alone_in_both_modes():
    text = "The quarterly report shows revenue up 12% year over year."
    assert redact.redact(text) == text and redact.redact(text, strict=True) == text


def test_strict_masks_a_bare_secret_assignment_line_that_the_default_mode_leaves():
    line = "  MY_SERVICE_KEY: plainvalue-123456\n"
    assert "plainvalue-123456" in redact.redact(line)
    assert "plainvalue-123456" not in redact.redact(line, strict=True)
    assert redact.redact("Token: expired") == "Token: expired"


def test_strict_is_idempotent_and_reports_hits():
    once, hits = redact.scrub("DB_PASSWORD=supersecretvalue123", strict=True)
    assert hits >= 1 and redact.redact(once, strict=True) == once
    assert redact.scrub("", strict=True) == ("", 0)
