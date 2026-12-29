"""Credential redaction of chat text (used by the episode lanes)."""

import itertools
import re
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
    ("The password for the router is hunter2xyz\nand it hangs on the fridge",
     "The password for the router is [REDACTED:password_pair]\nand it hangs on the fridge"),
    ("Пароль от роутера: hunter2x", "Пароль от роутера: [REDACTED:password_pair]"),
    # To the end of the line: a phrase or groups go on after the first word.
    ("The password is \"correct horse battery\", all small", "The password is [REDACTED:password_pair]"),
    ("password: correct horse battery staple", "password: [REDACTED:password_pair]"),
    ("The wifi password is 4F2A ABCD 9B1C, as printed", "The wifi password is [REDACTED:password_pair]"),
    ("Your app password: abcd efgh ijkl mnop", "Your app password: [REDACTED:password_pair]"),
    ("Your wifi password is **4821 7730 1192 5064**.", "Your wifi password is [REDACTED:password_pair]"),
    ("Your wifi password is `4821 7730 1192 5064`", "Your wifi password is [REDACTED:password_pair]"),
    ("Your API key is 48217730 1192 5064", "Your API key is [REDACTED:api_key_label]"),
    # Bold type, JSON, a code fence, a table, a variable, a bracket, another label in between.
    ("**Password:** hunter2x", "**Password:** [REDACTED:password_pair]"),
    ("**Password**: sunflower", "**Password**: [REDACTED:password_pair]"),
    ("**Password** hunter2x", "**Password** [REDACTED:password_pair]"),
    ("**Password (router):** hunter2x", "**Password [REDACTED:password_pair] [REDACTED:password_pair]"),
    ("__Password__ (router): hunter2x", "__Password__ (router): [REDACTED:password_pair]"),
    ("**Access password (guest):** hunter2", "**Access password [REDACTED:password_pair] [REDACTED:password_pair]"),
    ("Password (router) is hunter2x", "Password [REDACTED:password_pair] is [REDACTED:password_pair]"),
    ("Password (router):\nhunter2x", "Password [REDACTED:password_pair]\n[REDACTED:password_pair]"),
    ("**Password:**\n```\nhunter2x\n```", "**Password:**\n```\n[REDACTED:password_pair]\n```"),
    ("1. Password:\n\n   ```text\n   hunter2x\n   ```", "1. Password:\n\n   [REDACTED:password_pair]\n   [REDACTED:password_pair]\n   ```"),
    ("| Password | hunter2x |", "| Password | [REDACTED:password_pair]"),
    ("POSTGRES_PASSWORD=hunter2x\nPOSTGRES_USER=ari", "POSTGRES_PASSWORD=[REDACTED:password_pair]\nPOSTGRES_USER=ari"),
    ('{\\"password\\": \\"hunter2x\\"}', '{\\"password\\": [REDACTED:password_pair]'),
    ("- **Password for the router:** `hunter2x`", "- **Password for the router:** [REDACTED:password_pair]"),
    ('{"user": "ari", "password": "hunter2x"}', '{"user": "ari", "password": [REDACTED:password_pair]'),
    ("The password is:\n\n```\nhunter2x\n```\nKeep it.", "The password is:\n\n```\n[REDACTED:password_pair]\n```\nKeep it."),
    ("Password (router): hunter2x", "Password [REDACTED:password_pair] [REDACTED:password_pair]"),
    ("The new password: password hunter2x", "The new password: [REDACTED:password_pair]"),
    ("Passphrase password hunter2x", "Passphrase password [REDACTED:password_pair]"),
    ("The passphrase is \"correct horse\"", "The passphrase is [REDACTED:password_pair]"),
    ("Passwort: hunter2x", "Passwort: [REDACTED:password_pair]"),
    ("Das Passwort für den Router lautet hunter2x", "Das Passwort für den Router lautet [REDACTED:password_pair]"),
    ("The password for the war room is hunter2x", "The password for the war room is [REDACTED:password_pair]"),
    ("Password for the IST office: hunter2x", "Password for the IST office: [REDACTED:password_pair]"),
    ("Adminpasswort: hunter2x", "Adminpasswort: [REDACTED:password_pair]"),
    ("dbPassword=hunter2x", "dbPassword=[REDACTED:password_pair]"),
    ("DB2PASSWORD=hunter2x", "DB2PASSWORD=[REDACTED:password_pair]"),
    ("Passwort der Fritzbox: hunter2x", "Passwort der Fritzbox: [REDACTED:password_pair]"),
    ("**Password for the wifi:** sunflower  \nnext", "**Password for the wifi:** [REDACTED:password_pair]\nnext"),
    ("**Password for the wifi:** sunflower 🌻", "**Password for the wifi:** [REDACTED:password_pair]"),
    ("**App password for the mail:** abcd efgh\xa0ijkl mnop", "**App password for the mail:** [REDACTED:password_pair]"),
    ("Password :\n- hunter2x", "Password :\n- [REDACTED:password_pair]"),
    ("WiFi password: 482 177 305 119", "WiFi password: [REDACTED:password_pair]"),
    ("**Client secret:** `hunter2xyz`", "**Client secret:** [REDACTED:api_key_label]"),
    ("OAUTH_CLIENT_SECRET=hunter2xyz", "OAUTH_CLIENT_SECRET=[REDACTED:api_key_label]"),
    ("**Secret key:** `jbsw y3dp ehpk 3pxp`", "**Secret key:** [REDACTED:api_key_label]"),
    ("> **Password:**\n> - hunter2x", "> **Password:**\n> - [REDACTED:password_pair]"),
    ("**Das Kennwort ist:** hunter2x", "**Das Kennwort ist:** [REDACTED:password_pair]"),
    ("вход с паролем hunter2x", "вход с паролем [REDACTED:password_pair]"),
    ("„Passwort“: hunter2x", "„Passwort“: [REDACTED:password_pair]"),
    ("»Passwort«: hunter2x", "»Passwort«: [REDACTED:password_pair]"),
    ("The password is " + "a" * 999 + "1", "The password is [REDACTED:password_pair]"),
    ("**Password:** ||`hunter2x`||", "**Password:** ||[REDACTED:password_pair]"),
    ("|Password|hunter2x|", "|Password|[REDACTED:password_pair]"),
    ("| **Password** | sunflower |", "| **Password** | [REDACTED:password_pair]"),
    ("| Password for the wifi | `hunter2x` |", "| Password for the wifi | [REDACTED:password_pair]"),
    ("| Password for the wifi: | sunflower |", "| Password for the wifi: | [REDACTED:password_pair]"),
    ("**Password** *(guest network)*: hunter2x", "**Password** *(guest network)*: [REDACTED:password_pair]"),
    ("**Password:**\n```JSON \nhunter2x\n```", "**Password:**\n```JSON \n[REDACTED:password_pair]\n```"),
    ("**Password:**\n> hunter2x", "**Password:**\n> [REDACTED:password_pair]"),
    ("Passwort für den Router: hunter2x", "Passwort für den Router: [REDACTED:password_pair]"),
    ("Password (router) for guests: hunter2x", "Password [REDACTED:password_pair] for guests: [REDACTED:password_pair]"),
    ("**The password is** hunter2x", "**The password [REDACTED:password_pair] [REDACTED:password_pair]"),
    ("**Password (router) is:** hunter2x", "**Password [REDACTED:password_pair] is:** [REDACTED:password_pair]"),
    ("The password for the server (192.0.2.1:22) is hunter2x", "The password for the server (192.0.2.1:22) is [REDACTED:password_pair]"),
    ("Passwort vom Router:\n- hunter2x", "Passwort vom Router:\n- [REDACTED:password_pair]"),
    ("DB_PASSWORD_PROD=hunter2x", "DB_PASSWORD_PROD=[REDACTED:password_pair]"),
    ("The new password\n\n```\nhunter2x\n```", "The new password\n\n```\n[REDACTED:password_pair]\n```"),
    ("**Password (router)**\n```\nsunflower\n```", "**Password [REDACTED:password_pair]\n```\n[REDACTED:password_pair]\n```"),
    # What one rule hides takes no label and no part of a value from another.
    ("curl -d 'user=admin&password=Xk7q9p#pL2mvT' http://192.0.2.1/login", "curl -d 'user=admin[REDACTED:password_pair]"),
    ("AT61 1904 3002 3457 3201 PASSWORD: hunter2x", "[REDACTED:iban]: [REDACTED:password_pair]")])
def test_what_the_ledger_refuses_after_a_label_is_masked(text, masked):
    assert redact(text) == (masked, masked.count("[REDACTED:")) and holds_secret(text)


@pytest.mark.parametrize("worn", [
    "{}", "**{}**", "__{}__", "~~{}~~", '"{}"', "\u00ab{}\u00bb", "`{}`", "**`{}`**", "({})", "[{}]", "||{}||", "<b>{}</b>", '\\"{}\\"',
    "{} \U0001f511"])
def test_a_value_is_found_behind_a_label_whatever_dresses_it_up(worn):
    """Every dress with every kind of sign that gives a value, inside it and behind it, and all that may stand in front of the
    value. An item of a list is one only when it is no plain word."""
    shown = []
    for label, sign, value in itertools.product(
            ("Password", "Password (router)", "Password (router) (new)", "DB_PASSWORD", "API key", "Password for the router (192.0.2.1:80, upstairs)"),
            (":", "=", " |", " :=", " =>", ""), ("sunflower", "**sunflower**", "`Sun88flower`")):
        for between in ("\n```\n", "\n\n   ```text\n   ", "\n~~~\n", *((" ", "\n", "\n\n> ", " ** ") if sign else ()),
                        *(("\n- ",) if sign == ":" and "8" in value and "|" not in worn else ())):
            shown += [text for text in (worn.format(label) + sign + between + value, worn.format(label + sign) + between + value)
                      if value.strip("*`") in redact(text)[0] or not holds_secret(text)]
    assert not shown


def test_a_password_for_a_card_is_masked_beside_its_number():
    assert redact("The password for the card 4111 1111 1111 1111 is hunter2x") == (
        "The password for the card [REDACTED:card]is [REDACTED:password_pair]", 2)


def test_redact_provider_tokens():
    out, _ = redact("sk-proj-abcdefghijklmnop1234567890 and ghp_AbCdEf0123456789AbCdEf0123456789AB")
    assert "sk-proj-" not in out.replace("sk-proj-[REDACTED", "")  # label prefix kept is fine
    assert "ghp_" not in out or out.count("ghp_") == 0


@pytest.mark.parametrize("token", ["github_pat_" + "Ab3x" * 5 + "Ab_" + "Ab3x" * 9, "123456789:" + "Ab3_-" * 7])
def test_a_token_is_known_by_its_shape(token):
    for text in (f"{token} is the new one", f"`{token}`", f"curl https://api.example.com/bot{token}/getMe" if ":" in token else token):
        assert redact(text) == (text.replace(token, "[REDACTED:sk_token]"), 1) and holds_secret(text)


@pytest.mark.parametrize("text", [
    "agent:main:telegram:dm:123456789:01234567-89ab-cdef-0123-456789abcdef", "The CI reads github_pat_for_the_release_workflow",
    "arn:aws:sns:eu-central-1:123456789012:orders-dead-letter-queue-production", "The client secret meetings are over"])
def test_a_name_is_no_token(text):
    assert redact(text) == (text, 0) and not holds_secret(text)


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


@pytest.mark.parametrize("text", [
    "```\necho $DB_PASSWORD\n```\n\nThen restart the gateway.",  # a code fence that closes
    "Passwords:\n- never reuse them.", "Two passwords: one for work, one for home.",
    "The password is only ever used once here.", "The API key from June 2024 will expire.", "The owner moved from LastPass passwords -> 1Password.",
    "Follows this advice on passwords for the family: longer = better."])
def test_what_stands_behind_a_label_stays_when_it_is_no_value(text):
    assert redact(text) == (text, 0) and not holds_secret(text)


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
    ("1 " * 40 + "4111 1111 1111 1111", True), ("1111 4111 1111 1111 1112", False), ("+4111 1111 1111 1111", False),
    ("Phone +49 170 1234567 4111 1111 1111 1111", True), ("Paid 2026-12-28 4111 1111 1111 1111EUR", True)])
def test_a_card_number_is_found_between_other_digits_and_masked_whole(text, found):
    assert holds_secret(text) is found and not (found and re.search(r"\d", redact(text)[0].replace("room 12", "")))


_KEY = "KEY-----"  # apart, or the repo's own scan for secrets stops here


@pytest.mark.parametrize("text, masked", [
    ("postgres://user:super!secret@db.example.com/prod", "postgres://user[REDACTED:uri_credentials]db.example.com/prod"),
    ("redis://:p#ss$w0rd@cache:6379", "redis://[REDACTED:uri_credentials]cache:6379"),
    # Another rule hides the link's scheme: the password is found in the text as it came.
    ("Bearer postgres://ari:hunter2!x@db.example/app", "Bearer[REDACTED:bearer]://ari[REDACTED:uri_credentials]db.example/app"),
    (f"-----BEGIN OPENSSH PRIVATE {_KEY}\nb3Blbn\nQyNTUx\n-----END OPENSSH PRIVATE {_KEY}\nis the key.",
     "[REDACTED:private_key]\nis the key."),
    (f"Use -----BEGIN RSA PRIVATE {_KEY}\nb3Blbn …", "Use [REDACTED:private_key]"),
    (f"Use -----begin rsa private {_KEY.lower()}\nb3Blbn …", "Use [REDACTED:private_key]"),
    ("-----BEGIN PUBLIC KEY-----", None), ("Runs http://localhost:8080/ and writes to a@b.example", None),
    ("Reads https://social.example/@ari:notes", None), ("Joined https://example.com:8443 as @ari", None)])
def test_a_password_in_a_link_and_a_private_key_are_refused_and_masked(text, masked):
    assert redact(text)[0] == (masked or text) and holds_secret(text) is bool(masked)
