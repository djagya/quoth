"""Credential redaction for chat text: tokens, keys, passwords, URI credentials, IBAN and
card numbers. Hygiene, not privacy: the episode lanes store what remains verbatim."""

from __future__ import annotations

import re
from collections.abc import Iterator
from functools import partial

# NOTE: separators are a single literal char (: = - or whitespace run); a
# character class like [:=] also swallows the value's first char.
_SEP = r"([ \t]*[=:][ \t]*|[ \t]+)"
# What a pattern hides is its group `value`, or all it finds.
_REDACTIONS: list[tuple[str, re.Pattern[str]]] = [
    # Bearer + optional whitespace + token; with whitespace an 8+ char token
    # suffices, concatenated (no whitespace) requires 20+ so prose like
    # "the bearer of" is untouched.
    ("bearer", re.compile(
        r"(?i)\b(bearer)(?P<value>\s+[A-Za-z0-9\-._~+/]{8,}={0,2}|[A-Za-z0-9\-._~+/]{20,}={0,2})")),
    ("api_key_label", re.compile(
        r"(?i)((?:api|secret|access|auth|private)[-_ ]?(?:key|token|password|pwd|secret))"
        + _SEP + r"([A-Za-z0-9\-._~+/]{8,}={0,2})")),
    ("sk_token", re.compile(r"\b(sk-[A-Za-z0-9\-_]{10,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9]{20,}\w*"
                            r"|xox[baprs]-[A-Za-z0-9\-]{10,})"
                            r"|(?<!\d)\d{8,11}:[\w-]{35}(?![\w-])")),  # a Telegram bot's, also in a link ("/bot123…:…/getMe")
    ("password_pair", re.compile(
        r"(?i)\b(password|passwd|pwd|пароль)\b" + _SEP + r"(?P<value>\S{4,})")),
    # A password in a link may have any sign, '@' too: the match goes back to the
    # LAST '@' in the run, so `user:p@ss@host` redacts the full userinfo. Worst
    # case it swallows the host too — over-redaction, never a leak. '/' is
    # excluded so the match cannot run past the path into a later '@'.
    ("uri_credentials", re.compile(
        r"(?i)\b([a-z][a-z0-9+.\-]{1,15}://)[^\s/:@]*(?P<value>:[^\s/]+@)")),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,3})?\b")),
    # With the digits that go on behind: `holds_secret` finds a card among them (a date or a phone number in front).
    ("card", re.compile(r"\b(?:\d[ -]?){13,19}\b(?:[+\d -]*\d)?")),
    # Bare key ids that no label or prefix above names.
    ("aws_key_id", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("op_ref_secret", re.compile(r"\bops_[A-Za-z0-9]{20,}\b")),
    ("jwt", re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")),
    ("link_token", re.compile(r"(?i)[?&#][\w-]*(?:token|secret|password|pwd|api_?key|signature)="
                              r"(?=[^\s&#]*[\d\U0010fff0-\U0010ffff]|[^\s&#]{16})[^\s&#]{6,}")),
    # To its last line, or to the end of a text that is cut.
    ("private_key", re.compile(r"(?is)-----BEGIN [A-Z ]{0,30}PRIVATE KEY.*?(?:-----END [A-Z ]{0,30}PRIVATE KEY-----|\Z)")),
]
# What is hidden is overwritten character by character, so what is left keeps its place: with a sign for each placeholder's
# name, the last code points of Unicode, which are private and which no pattern but `link_token` names. Where rules hide the
# same, the first of these names it (the highest sign).
_NAMES = ["password_pair", "api_key_label"] + [name for name, _ in _REDACTIONS]  # the first two: found by `_READINGS`
_SIGNS = [chr(0x10ffff - i) for i in range(len(_NAMES))]


def redact(text: str) -> tuple[str, int]:
    """Replace credential-looking fragments. Returns (text, hit_count). Every rule the ledger refuses by (the list above and
    `_READINGS`) reads the text as it came, and the list also what its rules before have left: what any of them finds is hidden.
    What stands after a label is hidden to the end of its line: where a password ends ("4F2A 9B1C 77DE", a phrase) no sign tells."""
    labelled = list(text)
    for m in _values(text):
        labelled[m.start("value")] = _SIGNS[0 if m[1] else 1]
    masks, left = [re.sub(f"[{_SIGNS[1]}{_SIGNS[0]}].*", lambda m: m[0][0] * len(m[0]), "".join(labelled))], text
    for sign, (_, pat) in zip(_SIGNS[2:], _REDACTIONS):
        hide = partial(_hidden, sign)
        masks.append(pat.sub(hide, text))
        left = pat.sub(hide, left)
    return re.subn(f"[{_SIGNS[-1]}-{_SIGNS[0]}]+", lambda m: f"[REDACTED:{_NAMES[_SIGNS.index(max(m[0]))]}]",
                   "".join(map(max, left, *masks)))


def _hidden(sign: str, m: re.Match[str]) -> str:
    """`m`, as long as it was, with `sign` for each character of what it hides."""
    value = m.groupdict().get("value", m[0])
    return m[0].removesuffix(value) + sign * len(value)


# What stands after a label ("password", "passwords", "password's"), which what it is for ("for the router", "for St. Anna",
# "for the wifi, upstairs,") and an "is", a "was" or a dash may part from it. The match is empty, so that each label is
# looked at, also one that stands in another or where its value would.
def _labelled(sign: str, bare: str = r"\s+", far: str = "", near: str = "", inner: str = "", skip: str = "",
              groups: str = "") -> re.Pattern[str]:
    is_ = (r"\s+(?:is|are|was|это|был|[-\u2013\u2014]|(?(de)(?-i:ist|war|lautet)|(?!)))"  # not "for the war room"
           r"(?=" + near + r"[\s:=])")
    gives = r"\s*(?:" + sign + r"|:(?!(?<=\d:)\d))"  # no ":" of a time
    return re.compile(
        r"(?i)(?=(?:(?<!\b1)(password|(?:pass|kenn)wor(?P<de>t)|passwd|pwd|passphrase|парол(?:[ьияею]|ем))"
        r"|(?:api|secret|access|auth|private)[-_ ]?(?:key|token|password|pwd|secret)|client[-_ ]?secret)(?:['\u2019]?s)?(?![^\W_])"
        r"(?:" + far + r"(?P<use>\s+(?:for|to|of|on|at|fürs?|vom|von|zum|zur|der|des|im|am|bei|beim|от|для|к|на)\s"
        r"(?>" + inner + r"[^\n.,;!?:=]|,[^\n.,;!?:=]{1,60},"
        r"|\.(?:(?=\S)|(?=\s)(?-i:(?<=\.[A-ZА-ЯЁ]\.)|(?<=\b[A-ZА-ЯЁ]\w\.)))){1,120}?)?"
        r"(?=" + is_ + "|" + gives + r")|" + near + r")(?:" + is_ + near + r")?"
        r"(?:(?P<gives>" + gives + r"\s*+" + skip + r")|" + bare + r")(?P<value>" + groups + r"(?(1)\S{4,999}|\S{8,999})))")


# A text is read twice: as it stands, and with what a chat message dresses a label up in. In front of an "is", or of what
# gives the value (here also a table's "|" and a code fence), that is any sign, a bracket or tag, and the rest of a variable's
# name; in front of a bare value the signs of bold type and quotes. Behind what gives the value, words of signs alone and a
# code fence's first line are passed over. An item of a list on the next line counts as a bare value ("Passwords:\n- never …").
_FENCE = r"(?:> )?(?:```|~~~)[^\n`]{0,60}\n(?!\s*(?:\n|```|~~~))"  # one that opens: no blank line behind it
_BRACKET = r"[(\[<][^()\[\]<>\n]{1,60}[)\]>]"
_BOLD = r"(?:</\w{1,9}>|[*_~\\`\"'\u2018\u2019\u201c\u201d\u00ab\u00bb])*+"
_ANY = r"(?:</\w{1,9}>|[^\w\s.,;!?|]|_){0,99}+"
_READINGS = (_labelled("="), _labelled(
    "[=|]|" + _FENCE, near=_BOLD, inner=_BRACKET + "|",
    far=r"(?:[ \t]*(?:" + _BRACKET + r"|(?<=_)\w{1,60}|[^\w\s:=|.,;!?\u2013\u2014-]|_)){0,30}+",
    skip=r"(?:" + _FENCE + r"|(?![-\u2022]\s)" + _ANY + r"[\s|]\s*+){0,9}+",
    bare=r"(?:[ \t]*+:[ \t]*+" + _ANY + "|" + _BOLD + r")\s+(?:(?<=\n)[ \t]*(?:[>\u2022-]\s+){1,3})?",
    groups=r"[^\w\s]{0,3}(?:\d{1,3}(?:[ \xa0]\d{1,3}){2,9}|\w{4}(?:[ \xa0]\w{4}){3,9})\b\S*|"))  # "482 177 305", "jbsw y3dp …"
_PLAIN = re.compile(r"[^\w\"'\u201c\u201e\u00ab`]*[^\W\d_]+(?:[-'\u2019/][^\W\d_]+)*\W*")
_MORE = re.compile(r" [^\w\n]*\w")  # another word on the line
_SITE = re.compile(r"[^\W\d_]+(?:\.[^\W\d_]+)+[.,;]?")
_MIXED_CASE = re.compile(r"[a-zа-яё][A-ZА-ЯЁ]")
_CARD_START = re.compile(r"4|5[1-5]|2[2-7]|3[04-9]|6")  # what card networks issue: no year, no phone's 0


def _values(text: str) -> Iterator[re.Match[str]]:
    """What stands behind the labels in `text`."""
    return (m for reading in _READINGS for m in reading.finditer(text) if _is_value(m))


def _is_value(m: re.Match[str]) -> bool:
    """Whether what `_READINGS` found is a value: it is quoted, or no plain word ("hunter2x", "XkQpLm"), or a ":" or "="
    gives it. After "for the router" a ":" can also begin an explanation: there a plain word is a value only as the last
    one, or in groups ("abcd efgh ijkl mnop"). Prose otherwise ("password manager", "the password is long"); without a sign
    the first of the groups decides ("the password from June 2024")."""
    value, given, end = m["value"], m["gives"], m.end("value")
    groups = value.split()
    if m.string[end:end + 1].strip():  # cut: no word is that long
        return True
    if m["use"] and given and not set("=|`~") & set(given):
        given = value[-1] in ".!?" or groups[1:] or not _MORE.match(m.string, end)
        if not given and _SITE.fullmatch(value):
            return False
    return bool(given) or not _PLAIN.fullmatch(groups[0]) or bool(_MIXED_CASE.search(value))


def holds_secret(text: str) -> bool:
    """`text` holds a credential the ledger must refuse. Chat text is masked on the same rules
    (`redact`), on any match; here a word after a label must look like a value (`_is_value`), and a long number is a card
    only when it has a card's start, length and check digit (a phone number or two dates have not)."""
    if next(_values(text), None):
        return True
    for label, pat in _REDACTIONS:
        for m in pat.finditer(text):
            if label == "card":
                if _holds_card(text[max(0, m.start() - 1):m.end()]):  # with a "+" in front: a phone number
                    return True
            elif label not in ("api_key_label", "password_pair", "bearer") or label == "bearer" and not _PLAIN.fullmatch(m[2]):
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
