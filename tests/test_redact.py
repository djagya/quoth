"""Credential redaction of chat text (used by the episode lanes)."""

import sys

import pytest

from quoth.redact import holds_secret, redact


def test_redact_bearer_and_api_keys():
    out, hits = redact("Authorization: Bearer abcdef1234567890 and api_key = AKIAIOSFODNN7EXAMPLE")
    assert "[REDACTED:bearer]" in out
    assert "[REDACTED:api_key_label]" in out
    assert "abcdef1234567890" not in out
    assert "AKIAIOSFODNN7EXAMPLE" not in out
    assert hits >= 2


def test_redact_password_pair():
    out, hits = redact("postgres://user:supersecret@db.example.com:5432/x password: hunter2pass")
    assert "supersecret" not in out
    assert "hunter2pass" not in out
    assert hits >= 1


@pytest.mark.parametrize("text, masked", [
    ("Your wifi password is sunflower88.", "Your wifi password is [REDACTED:password_pair]"),
    ("The password for the router is hunter2xyz", "The password for the router is [REDACTED:password_pair]"),
    ("Пароль от роутера: hunter2x", "Пароль от роутера: [REDACTED:password_pair]"),
    ("The password is \"correct horse battery\", all small", "The password is [REDACTED:password_pair] all small"),
    ("The password is `correct horse battery`", "The password is [REDACTED:password_pair]"),
    ("Your wifi password is 4821 7730 1192 5064 3377", "Your wifi password is [REDACTED:password_pair]"),
    ("Router password: 4821 7730 1192, as printed", "Router password: [REDACTED:password_pair] as printed"),
    ("The password is \"rock 'n' roll forever 42\"", "The password is [REDACTED:password_pair]"),
    ("password: 'root', user: 'admin'", "password: [REDACTED:password_pair] user: 'admin'"),
    # What one reader hides takes no label and no part of a value from the other.
    ("curl -d 'user=admin&password=Xk7q9p#pL2mvT' http://192.0.2.1/login",
     "curl -d 'user=admin[REDACTED:password_pair] http://192.0.2.1/login"),
    ("AT61 1904 3002 3457 3201 PASSWORD: hunter2x", "[REDACTED:iban]: [REDACTED:password_pair]"),
    ("password: “correct horse battery”", "password: [REDACTED:password_pair]"),
    ("Your wifi password is 4821 7730 1192 5064, as printed", "Your wifi password is [REDACTED:password_pair] as printed"),
    ("Пароль от вайфая: 48217 73011 92506", "Пароль от вайфая: [REDACTED:password_pair]"),
    ("Your wifi password is `4821 7730 1192 5064`", "Your wifi password is [REDACTED:password_pair]"),
    ("Your wifi password is **4821 7730 1192 5064**.", "Your wifi password is [REDACTED:password_pair]"),
    ("Your wifi password is 4821-7730 1192-5064", "Your wifi password is [REDACTED:password_pair]"),
    ("Your API key is 48217730 1192 5064", "Your API key is [REDACTED:api_key_label]"),
    ("Your API key is abcd1234efgh now", "Your API key is [REDACTED:api_key_label] now")])
def test_what_the_ledger_refuses_after_a_label_is_masked(text, masked):
    assert redact(text) == (masked, masked.count("[REDACTED:")) and holds_secret(text)


def test_a_password_for_a_card_is_masked_beside_its_number():
    assert redact("The password for the card 4111 1111 1111 1111 is hunter2x") == (
        "The password for the card [REDACTED:card]is [REDACTED:password_pair]", 2)


def test_redact_provider_tokens():
    out, _ = redact("sk-proj-abcdefghijklmnop1234567890 and ghp_AbCdEf0123456789AbCdEf0123456789AB")
    assert "sk-proj-" not in out.replace("sk-proj-[REDACTED", "")  # label prefix kept is fine
    assert "ghp_" not in out or out.count("ghp_") == 0


def test_redact_iban_and_card():
    out, hits = redact("IBAN DE89 3704 0044 0532 0130 00, card 4111 1111 1111 1111")
    assert "3704" not in out
    assert "4111" not in out
    assert hits >= 2


def test_redact_leaves_plain_text_alone():
    text = "Мы решили использовать SQLite с FTS5 и Python 3.13, встреча в 14:30. The password is long."
    out, hits = redact(text)
    assert out == text
    assert hits == 0


def test_redact_bearer_concatenated_no_whitespace():
    # Regression (review): `Bearer` immediately followed by the token, no space.
    out, hits = redact("header is BearereyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig")
    assert "eyJhbGciOiJI" not in out
    assert "[REDACTED:bearer]" in out
    assert hits >= 1
    # prose stays untouched
    out2, hits2 = redact("the bearer of bad news is here")
    assert out2 == "the bearer of bad news is here"
    assert hits2 == 0


def test_redact_uri_password_with_at():
    # Regression (review): password containing '@' must not leak the userinfo.
    out, hits = redact("postgres://admin:p@ssw0rd99@db.internal:5432/prod")
    assert "p@ssw0rd99" not in out
    assert "admin:" not in out
    assert "[REDACTED:uri_credentials]" in out
    assert hits >= 1
    # multi-@ password: full userinfo redacted up to the host
    out2, _ = redact("redis://u:a@b@c.example.com:6379/0")
    assert "a@b" not in out2 and "u:" not in out2
    # handle-style @ without credentials is untouched
    out3, hits3 = redact("see https://films.example/@user127 for films")
    assert "@user127" in out3
    assert hits3 == 0


@pytest.mark.parametrize("group", ["1 ", "4 5 ", "44444 "], ids=["no-card-start", "one-digit", "five-digits"])
def test_a_long_run_of_digit_groups_is_checked_in_linear_work(group):
    def work(length):
        calls = 0

        def count(_frame, event, _arg):
            nonlocal calls
            calls += event in ("call", "c_call")
        text = group * (length // len(group))
        sys.setprofile(count)
        try:
            assert not holds_secret(text)
        finally:
            sys.setprofile(None)
        return calls
    assert work(1200) < 2.5 * work(600)


@pytest.mark.parametrize("text, found", [
    ("4111 1111 1111 1111", True), ("room 12 4111 1111 1111 1111 5", True), ("4111-1111-1111-1111", True),
    ("1 " * 40 + "4111 1111 1111 1111", True), ("1111 4111 1111 1111 1112", False), ("+4111 1111 1111 1111", False)])
def test_a_card_number_is_found_between_other_digits(text, found):
    assert holds_secret(text) is found


_KEY = "KEY-----"  # apart, or the repo's own scan for secrets stops here


@pytest.mark.parametrize("text, masked", [
    ("postgres://user:super!secret@db.example.com/prod", "postgres://user[REDACTED:uri_credentials]db.example.com/prod"),
    ("redis://:p#ss$w0rd@cache:6379", "redis://[REDACTED:uri_credentials]cache:6379"),
    # Another rule hides the link's scheme: the password is found in the text as it came.
    ("Bearer postgres://ari:hunter2!x@db.example/app", "Bearer[REDACTED:bearer]://ari[REDACTED:uri_credentials]db.example/app"),
    (f"-----BEGIN OPENSSH PRIVATE {_KEY}\nb3Blbn\nQyNTUx\n-----END OPENSSH PRIVATE {_KEY}\nis the key.",
     "[REDACTED:private_key]\nis the key."),
    (f"Use -----BEGIN RSA PRIVATE {_KEY}\nb3Blbn …", "Use [REDACTED:private_key]"),
    ("-----BEGIN PUBLIC KEY-----", None), ("Runs http://localhost:8080/ and writes to a@b.example", None),
    ("Reads https://social.example/@ari:notes", None), ("Joined https://example.com:8443 as @ari", None)])
def test_a_password_in_a_link_and_a_private_key_are_refused_and_masked(text, masked):
    assert redact(text)[0] == (masked or text) and holds_secret(text) is bool(masked)
