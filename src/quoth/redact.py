"""Credential redaction for chat text: tokens, keys, passwords, URI credentials, IBAN and
card numbers. Hygiene, not privacy: the episode lanes store what remains verbatim."""

from __future__ import annotations

import re
from functools import partial

# NOTE: separators are a single literal char (: = - or whitespace run); a
# character class like [:=] also swallows the value's first char.
_SEP = r"([ \t]*[=:][ \t]*|[ \t]+)"
_REDACTIONS: list[tuple[str, re.Pattern[str]]] = [
    # Bearer + optional whitespace + token; with whitespace an 8+ char token
    # suffices, concatenated (no whitespace) requires 20+ so prose like
    # "the bearer of" is untouched.
    ("bearer", re.compile(
        r"(?i)\b(bearer)(\s+[A-Za-z0-9\-._~+/]{8,}={0,2}|[A-Za-z0-9\-._~+/]{20,}={0,2})")),
    ("sk_token", re.compile(r"\b(sk-[A-Za-z0-9\-_]{10,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,})")),
    # Password class includes '@' and is greedy: the match backtracks to the
    # LAST '@' in the run, so `user:p@ss@host` redacts the full userinfo even
    # when the password contains '@'. Worst case it swallows the host too —
    # over-redaction, never a leak. '/' is excluded so the match cannot run
    # past the path into a later '@'.
    ("uri_credentials", re.compile(
        r"(?i)\b([a-z][a-z0-9+.\-]{1,15}://)([A-Za-z0-9._%\-]{1,}):([A-Za-z0-9._%\-@]{1,})@")),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,3})?\b")),
    ("card", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    # Bare key ids that no label or prefix above names.
    ("aws_key_id", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("op_ref_secret", re.compile(r"\bops_[A-Za-z0-9]{20,}\b")),
    ("jwt", re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")),
    ("link_token", re.compile(r"(?i)[?&#][\w-]*(?:token|secret|password|pwd|api_?key|signature)="
                              r"(?=[^\s&#]*\d|[^\s&#]{16})[^\s&#]{6,}")),
]
# Whatever stands right after a label.
_LABEL_PAIRS: list[tuple[str, re.Pattern[str]]] = [
    ("api_key_label", re.compile(
        r"(?i)((?:api|secret|access|auth|private)[-_ ]?(?:key|token|password|pwd|secret))"
        + _SEP + r"([A-Za-z0-9\-._~+/]{8,}={0,2})")),
    ("password_pair", re.compile(
        r"(?i)\b(password|passwd|pwd|пароль)\b" + _SEP + r"(\S{4,})")),
]
_PLACEHOLDER = "[REDACTED:%s]"


def redact(text: str) -> tuple[str, int]:
    """Replace credential-looking fragments: what a pattern of its own knows, whole, then what stands after a label, as the
    ledger reads it (`_LABELLED`) and as a pair. Returns (text, hit_count)."""
    for label, pat in (*_REDACTIONS, ("", _LABELLED), *_LABEL_PAIRS):
        text = pat.sub(partial(_masked, label), text)
    return text, text.count(_PLACEHOLDER.partition("%")[0])


def _masked(label: str, m: re.Match[str]) -> str:
    """What `m` becomes: the placeholder, behind the label word or the scheme and user of a link."""
    if not label:
        label = "password_pair" if m[1] else "api_key_label"
        return m[0].removesuffix(m["value"]) + _PLACEHOLDER % label if _is_value(m) else m[0]
    g = m.groups()
    if g and g[0] and g[0].lower() in (
        "api", "secret", "access", "auth", "private", "password", "passwd", "pwd",
        "пароль", "bearer",
    ):
        # label word + separator kept, value replaced
        return f"{g[0]}{g[1] if len(g) > 2 else ''}{_PLACEHOLDER % label}"
    if label == "uri_credentials":
        return f"{g[0]}{g[1]}{_PLACEHOLDER % label}"
    return _PLACEHOLDER % label


# What stands after a label ("password", "passwords", "password's"), which what it is for ("for the router", "for St. Anna",
# "for the wifi, upstairs,") and an "is", a "was" or a dash may part from it.
_IS = r"\s+(?:is|are|was|это|был|[-\u2013\u2014])(?=[\s:=])"
_GIVES = r"\s*(?:=|:(?!(?<=\d:)\d))"  # no ":" of a time
_LABELLED = re.compile(r"(?i)(?:\b(password|passwd|pwd|парол[ьи])|(?:api|secret|access|auth|private)[-_ ]?"
                       r"(?:key|token|password|pwd|secret))(?:['\u2019]?s)?\b"
                       r"(?P<use>\s+(?:for|to|of|on|at|от|для|к|на)\s(?:[^\n.,;!?:=]|,[^\n.,;!?:=]{1,60},"
                       r"|\.(?:(?=\S)|(?=\s)(?-i:(?<=\.[A-ZА-ЯЁ]\.)|(?<=\b[A-ZА-ЯЁ]\w\.)))){1,120}?(?=" + _IS + "|" + _GIVES + r"))?"
                       r"(?:" + _IS + r")?(?P<gives>" + _GIVES + r"\s*|\s+)"
                       r"(?P<value>[\"\u201c\u201e\u00ab][^\"\u201c\u201d\u00bb\n]{6,200}[\"\u201c\u201d\u00bb]|(?(1)\S{4,}|\S{8,}))")
# A password in a link, whatever its signs, and a private key's first line.
_IN_LINK_OR_KEY = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,15}://[^\s/:@]*:[^\s/]+@|-----BEGIN [A-Z ]{0,30}PRIVATE KEY")
_PLAIN = re.compile(r"[^\w\"'\u201c\u201e\u00ab`]*[^\W\d_]+(?:[-'\u2019/][^\W\d_]+)*\W*")
_SITE = re.compile(r"[^\W\d_]+(?:\.[^\W\d_]+)+[.,;]?")
_MIXED_CASE = re.compile(r"[a-zа-яё][A-ZА-ЯЁ]")
_DIGIT_RUN = re.compile(r"[+\d -]+")
_CARD_START = re.compile(r"4|5[1-5]|2[2-7]|3[04-9]|6")  # what card networks issue: no year, no phone's 0


def _is_value(m: re.Match[str]) -> bool:
    """Whether what `_LABELLED` found is a value: it is quoted, or no plain word ("hunter2x", "XkQpLm"), or a ":" or "="
    gives it. After "for the router" a ":" can also begin an explanation: there a plain word is a value only as the last
    one. Prose otherwise ("password manager", "the password is long")."""
    value, given = m["value"], m["gives"].strip()
    if given == ":" and m["use"]:
        given = value[-1] in ".!?" or m.string[m.end():m.end() + 1] in ("", "\n")
        if not given and _SITE.fullmatch(value):
            return False
    return bool(given) or not _PLAIN.fullmatch(value) or bool(_MIXED_CASE.search(value))


def holds_secret(text: str) -> bool:
    """`text` holds a credential the ledger must refuse. Chat text is masked on any match of the list above
    (`redact`); here a word after a label must look like a value (`_is_value`), and a long number is a card only
    when it has a card's start, length and check digit (a phone number or two dates have not)."""
    if _IN_LINK_OR_KEY.search(text) or any(map(_is_value, _LABELLED.finditer(text))):
        return True
    read = 0  # a run of digits is read once, from the first match in it
    for label, pat in _REDACTIONS:
        for m in pat.finditer(text):
            if label == "card":
                if m.start() < read:
                    continue
                run = _DIGIT_RUN.search(text, max(0, m.start() - 1))
                read = run.end()
                if _holds_card(run[0]):
                    return True
            elif label != "bearer" or not _PLAIN.fullmatch(m[2]):
                return True
    return False


def _holds_card(number: str) -> bool:
    """Whether some digit groups in a row of `number` are a card number: its start, 14 to 19 digits, the Luhn check."""
    groups = re.findall(r"\+?\d+", number)
    for i, first in enumerate(groups):
        digits = ""
        for group in groups[i:i + 19] if _CARD_START.match(first) else ():
            digits += group
            if not digits.isdigit() or len(digits) > 19:
                break
            if len(digits) >= 14 and sum(sum(divmod(int(d) * (1 + n % 2), 10))
                                         for n, d in enumerate(reversed(digits))) % 10 == 0:
                return True
    return False
