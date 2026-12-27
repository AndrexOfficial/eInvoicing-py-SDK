"""SDI file naming.

The Sistema di Interscambio requires the transmitted file to be named
``{IdPaese}{IdCodice}_{progressivo}.xml`` where ``progressivo`` is a unique
alphanumeric ([A-Z0-9]) string, max 5 chars, that the transmitter must not
reuse. We encode a monotonically increasing counter in base-36 so a platform
only has to persist a single integer per transmitter.
"""
from __future__ import annotations

import re
import string
import unicodedata

from .errors import ValidationError

_ALPHABET = string.digits + string.ascii_uppercase  # base-36: 0-9 A-Z
_MAX = 36 ** 5  # progressivo space with 5 chars


class _InvalidName(ValidationError, ValueError):
    """A name that cannot be composed. A :class:`ValueError` too, which is what
    these functions raised up to 0.12.1."""


def to_base36(n: int, width: int = 5) -> str:
    """Encode a non-negative int as a zero-padded base-36 string."""
    if n < 0:
        raise _InvalidName("progressivo deve essere >= 0")
    if n >= _MAX:
        raise _InvalidName("progressivo esaurito: oltre 60M invii, ruota l'IdCodice trasmittente")
    out = ""
    while n:
        n, rem = divmod(n, 36)
        out = _ALPHABET[rem] + out
    return out.rjust(width, "0")


def sdi_filename(country_code: str, fiscal_code: str, progressive: int | str) -> str:
    """Build the SDI transmission filename.

    ``progressive`` may be an int (encoded to base-36) or an already-formatted
    alphanumeric string.

    :raises ValidationError: (and :class:`ValueError`) a country that is not two
        letters, an identifier that is not alphanumeric: they would put a path,
        or the word «None», in the name of a file.
    """
    if not re.fullmatch("[A-Za-z]{2}", country_code or ""):
        raise _InvalidName("nome file SdI: il paese è di due lettere")
    if not re.fullmatch("[A-Za-z0-9]{2,28}", fiscal_code or ""):
        raise _InvalidName("nome file SdI: l'identificativo ha da 2 a 28 lettere o cifre")
    prog = progressive if isinstance(progressive, str) else to_base36(progressive)
    prog = prog.upper()
    if not prog or len(prog) > 5 or any(c not in _ALPHABET for c in prog):
        raise _InvalidName("progressivo non valido: max 5 caratteri [A-Z0-9]")
    return f"{country_code.upper()}{fiscal_code}_{prog}.xml"


_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_filename(*parts: str | None, suffix: str = ".xml", fallback: str = "invoice") -> str:
    """A filesystem-safe name from whatever identifiers are available.

    Deliberately NOT :func:`sdi_filename`: that name is an Italian
    transmission requirement, and applying it to a UBL or CII document
    produced two bugs at once — a Swiss VAT number's dots leaked into the
    name, and a seller without a VAT number produced the literal
    ``"GBNone_00001.xml"``. Here a missing part is skipped, not stringified.
    """
    cleaned = [
        _UNSAFE.sub("-", str(part)).strip("-")
        for part in parts
        if part not in (None, "")
    ]
    stem = "_".join(c for c in cleaned if c) or fallback
    return f"{stem[:120]}{suffix}"


#: Device names Windows opens in place of a file, whatever the extension.
_DEVICE = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)", re.IGNORECASE)
#: Bytes of a saved name: file systems stop at 255, and hosts add a prefix.
_MAX_NAME_BYTES = 200


def storable_name(name: str, *, fallback: str = "allegato") -> str:
    """The name of a received file, made safe to save.

    An invoice names its own attachments, and ``../../etc/cron.d/x`` is a name
    the schema allows. What is kept is the last part of the path, readable as
    it was: accents and spaces stay, control and invisible characters go (one of
    them makes ``fdp.exe`` read ``exe.pdf``).
    """
    last = re.split(r"[/\\]", unicodedata.normalize("NFC", name or ""))[-1]
    kept = "".join(ch for ch in last if ch.isprintable())
    clean = re.sub(r'[<>:"|?*]', "_", kept).strip(" .") or fallback
    if _DEVICE.match(clean):
        clean = f"_{clean}"
    stem, dot, extension = clean.rpartition(".")
    if not dot or len(extension) > 10:
        stem, dot, extension = clean, "", ""
    room = _MAX_NAME_BYTES - len(f"{dot}{extension}".encode())
    return f"{stem.encode()[:room].decode(errors='ignore')}{dot}{extension}"
