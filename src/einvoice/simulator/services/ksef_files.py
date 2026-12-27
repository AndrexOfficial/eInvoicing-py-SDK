"""I file di KSeF: la fattura che arriva, il numero e l'UPO che tornano."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from ..._xml import parse_untrusted
from ...mock.days import fiscal_day
from ..ids import HEX_MARK
from ..network import SimulatedDocument
from .elements import child, local_name, text
from .ksef_keys import sha256_base64

__all__ = ["Faktura", "read_faktura", "ksef_number", "number_of", "write_upo"]

#: Quando il venditore non si sa: un NIP di forma giusta che la cifra di
#: controllo rende impossibile.
_NO_NIP = "1010000000"
_NIP = re.compile(r"[1-9]((\d[1-9])|([1-9]\d))\d{7}")
_NAMESPACE = "http://upo.schematy.mf.gov.pl/KSeF/v4-3"
#: Il nome del ricevente. L'ambiente di prova del Ministero scrive «Ministerstwo
#: Finansów - środowisko testowe (TE)»: anche qui si dice subito cosa non è.
UPO_ISSUER = "Ministerstwo Finansów - symulator einvoice (dokument testowy)"


@dataclass(frozen=True)
class Faktura:
    """Ciò che KSeF guarda di un FA."""

    seller: str
    kind: str
    number: str
    issued: date | None

    @property
    def identity(self) -> str:
        """Venditore, tipo e numero: due fatture uguali qui sono un duplicato."""
        return f"{self.seller}|{self.kind}|{self.number}"


def read_faktura(content: bytes) -> Faktura | None:
    """Legge un FA(2) o FA(3); ``None`` se il file non lo è, o ha il BOM
    («kodowana w UTF-8 bez znaku BOM»)."""
    if not content or content.startswith(b"\xef\xbb\xbf"):
        return None
    try:
        root = parse_untrusted(content)
    except ElementTree.ParseError:
        return None
    if local_name(root) != "Faktura":
        return None
    invoice = child(root, "Fa")
    try:
        issued = date.fromisoformat(text(invoice, "P_1"))
    except ValueError:
        issued = None
    return Faktura(seller=text(root, "Podmiot1", "DaneIdentyfikacyjne", "NIP"),
                   kind=text(invoice, "RodzajFaktury"), number=text(invoice, "P_2"), issued=issued)


def _crc8(text: str) -> str:
    """CRC-8, polinomio 0x07 («Numer KSeF – struktura i walidacja»)."""
    crc = 0
    for byte in text.encode("ascii"):
        crc ^= byte
        for _ in range(8):
            crc = (crc << 1 ^ 0x07) & 0xFF if crc & 0x80 else crc << 1 & 0xFF
    return f"{crc:02X}"


def ksef_number(document: SimulatedDocument) -> str:
    """Il numero KSeF: NIP del venditore, giorno, ``FA15E`` e il controllo giusto.

    Dipende solo dai riferimenti e dal NIP: due processi danno lo stesso.
    """
    return number_of(document.key, str(document.notes.get("nip") or ""), document.submission.submitted_at)


def number_of(key: str, nip: str, at: datetime) -> str:
    """Il numero di una fattura presa in quel momento; ``key`` è il nome che ha qui."""
    digits = hashlib.sha256(key.encode()).hexdigest()[:7].upper()
    number = f"{nip if _NIP.fullmatch(nip) else _NO_NIP}-{at:%Y%m%d}-{HEX_MARK}{digits}"
    return f"{number}-{_crc8(number)}"


def write_upo(document: SimulatedDocument, assigned: datetime) -> bytes:
    """L'UPO di una fattura, nella forma di ``upo-v4-3.xsd``.

    Solo ``NazwaPodmiotuPrzyjmujacego`` si scosta dallo schema, che lo fissa al
    nome del Ministero.
    """
    faktura: Faktura = document.notes["faktura"]
    nip = str(document.notes.get("nip") or _NO_NIP)
    session = document.key.partition("/")[0]
    rows = (
        ("NipSprzedawcy", faktura.seller or _NO_NIP),
        ("NumerKSeFDokumentu", ksef_number(document)),
        ("NumerFaktury", faktura.number),
        ("DataWystawieniaFaktury", (faktura.issued or fiscal_day(assigned)).isoformat()),
        ("DataPrzeslaniaDokumentu", document.submission.submitted_at.isoformat()),
        ("DataNadaniaNumeruKSeF", assigned.isoformat()),
        ("SkrotDokumentu", sha256_base64(document.content)),
        ("TrybWysylki", "Offline" if document.notes.get("offline") else "Online"))
    body = "".join(f"<{name}>{escape(value)}</{name}>" for name, value in rows)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Potwierdzenie xmlns="{_NAMESPACE}">'
        f"<NazwaPodmiotuPrzyjmujacego>{escape(UPO_ISSUER)}</NazwaPodmiotuPrzyjmujacego>"
        f"<NumerReferencyjnySesji>{session}</NumerReferencyjnySesji>"
        f"<Uwierzytelnienie><IdKontekstu><Nip>{escape(nip)}</Nip></IdKontekstu>"
        f"<NumerReferencyjnyTokenaKSeF>{session.replace('-SO-', '-TK-')}</NumerReferencyjnyTokenaKSeF>"
        "</Uwierzytelnienie>"
        "<NazwaStrukturyLogicznej>Schemat_FA(3)_v1-0E.xsd</NazwaStrukturyLogicznej>"
        "<KodFormularza>FA (3)</KodFormularza>"
        f"<Dokument>{body}</Dokument></Potwierdzenie>").encode()
