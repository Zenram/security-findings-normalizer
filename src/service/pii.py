"""PII masking (HW4 Step 3). Env used here: none.

Masked: e-mail, Ukrainian phone (+380 / 380 / 0XX, any spacing, dashes, parentheses), ІПН (10 digits, checksum checked),
payment card (13-19 digits, Luhn checked). NOT masked on purpose: CVE ids, hostnames, IPs, finding ids (they are the content
of the product), names of people (no reliable rule without a model), the corpus and the memory files.

`mask_pii` runs ONCE at the gateway on the user's question, so the model, the cache key and everything downstream only ever
see masks; `install_log_masking` is the second line: every log record of the process is masked before a handler sees it.
Known gap: a long digit string that passes the Luhn check (about 1 in 10) is masked as a card even if it is an id.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from src.service.tokens import TOKEN_PATTERN

EMAIL, PHONE, IPN, CARD = "EMAIL", "PHONE", "IPN", "CARD"

_SEP = r"[ \-.()]*"
_EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")
_PHONE_INTL_RE = re.compile(rf"(?<!\w)\+?38{_SEP}0{_SEP}\d{{2}}{_SEP}\d{{3}}{_SEP}\d{{2}}{_SEP}\d{{2}}(?!\d)")
_PHONE_LOCAL_RE = re.compile(r"(?<![\w\-.+])\(?0[3-9]\d\)?[ \-.]*\d{3}[ \-.]*\d{2}[ \-.]*\d{2}(?![\w])")
_CARD_RE = re.compile(r"(?<![\w\-.])\d(?:[ \-]?\d){12,18}(?![\w\-]|\.\d)")
_IPN_RE = re.compile(r"(?<![\w\-.])\d{10}(?![\w\-]|\.\d)")
_IPN_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)


def luhn_ok(digits: str) -> bool:
    """Luhn checksum of a string of digits."""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def ipn_ok(digits: str) -> bool:
    """The Ukrainian taxpayer number (ІПН): the 10th digit is a checksum of the first nine."""
    if len(digits) != 10 or not digits.isdigit():
        return False
    s = sum(int(d) * w for d, w in zip(digits[:9], _IPN_WEIGHTS))
    return (s % 11) % 10 == int(digits[9])


@dataclass(frozen=True)
class Masked:
    text: str
    counts: dict[str, int]      # kind -> how many were masked (never the values)


def mask_pii(text: str) -> Masked:
    """Replace every PII value by `[EMAIL]`, `[PHONE]`, `[IPN]` or `[CARD]` and count them per kind."""
    counts: dict[str, int] = {}

    def sub(kind: str, pattern: re.Pattern, s: str, check=None) -> str:
        def repl(m: re.Match) -> str:
            if check is not None and not check(re.sub(r"\D", "", m.group(0))):
                return m.group(0)
            counts[kind] = counts.get(kind, 0) + 1
            return f"[{kind}]"
        return pattern.sub(repl, s)

    out = sub("API_TOKEN", TOKEN_PATTERN, text)
    out = sub(EMAIL, _EMAIL_RE, out)
    out = sub(PHONE, _PHONE_INTL_RE, out)
    out = sub(CARD, _CARD_RE, out, lambda d: 13 <= len(d) <= 19 and luhn_ok(d))
    out = sub(IPN, _IPN_RE, out, ipn_ok)
    out = sub(PHONE, _PHONE_LOCAL_RE, out)
    return Masked(out, counts)


def mask(text: str) -> str:
    """The masked text only."""
    return mask_pii(text).text


# ------------------------------------------------------------------ logs

def install_log_masking() -> None:
    """Mask every log record of the process (message and traceback) before any handler sees it. Safe to call twice."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_pii_masking", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        try:
            message = record.getMessage()
            masked = mask(message)
            if masked != message:
                record.msg, record.args = masked, ()
            if record.exc_info and not record.exc_text:
                trace = logging.Formatter().formatException(record.exc_info)
                if mask(trace) != trace:
                    record.exc_text = mask(trace)
        except Exception:                          # a broken log call must stay the caller's problem, not ours
            pass
        return record

    factory._pii_masking = True                    # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
