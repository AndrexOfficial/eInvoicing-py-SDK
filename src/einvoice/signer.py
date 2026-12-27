"""CAdES signing of FatturaPA XML with a PKCS#12 certificate, and opening a ``.p7m``.

SdI admits two signatures: CAdES Baseline B (``.p7m``) and XAdES Baseline B
(specifiche tecniche SdI 1.8.5 of 20/11/2026, §2.1). This module makes the
first, with the XML inside the envelope: SHA-256, the certificate and its
chain, and the signed attributes ETSI EN 319 122-1 asks for at level B-B
(``content-type``, ``message-digest``, ``signing-time`` and
``signing-certificate-v2``).

What a file cannot say on its own
---------------------------------
Towards the public administration the certificate must be a **qualified
electronic-signature certificate** issued by a provider on the AgID list: an
ordinary TLS certificate makes a well-formed envelope that SdI refuses (00104,
00107). Many qualified certificates live in a smart card or in a remote signing
service and never come as a ``.p12``: there, sign with that service and hand the
signed file to the transport, or write a :class:`~einvoice.transport.Signer`.
The level with a time stamp (B-T) and the long-term ones are not made here.

``cryptography`` is an optional dependency (``pip install einvoice[signing]``)
and is imported lazily so the core package stays zero-dependency.
"""
from __future__ import annotations

import base64
import binascii
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ._asn1 import children, octets, tlv
from .errors import SigningUnavailable, ValidationError

__all__ = [
    "sign_cades", "sign_filename", "P12Signer",
    "SigningCertificate", "inspect_p12",
    "is_p7m", "extract_p7m", "unwrap_signed_file",
]


class _BrokenEnvelope(ValidationError, ValueError):
    """A ``.p7m`` that cannot be opened. A :class:`ValueError` too, which is what
    :func:`extract_p7m` raised up to 0.12.1."""


def sign_filename(name: str) -> str:
    """``IT01234567890_00001.xml`` → ``IT01234567890_00001.xml.p7m``."""
    return f"{name}.p7m"


# ── leggere un .p7m che arriva ───────────────────────────────────────────
#
# Le fatture ricevute da SdI arrivano spesso firmate CAdES: un file
# ``….xml.p7m`` che è una busta PKCS#7/CMS con l'XML dentro. Per leggerle serve
# tirarlo fuori, e per farlo non serve nessuna libreria: è una struttura ASN.1
# con un percorso fisso (ContentInfo → SignedData → encapContentInfo →
# eContent). Qui la si attraversa con la libreria standard, così una fattura
# passiva si legge anche dove l'extra ``signing`` non è installato.
#
# **Estrarre non è verificare.** Questa funzione non controlla la firma, né il
# certificato, né la catena: dice cosa c'è dentro la busta, non chi l'ha
# chiusa. Verificare una firma CAdES vuole una libreria crittografica e le
# liste di fiducia eIDAS; il pacchetto non lo fa e non finge di farlo.
#
# Le buste vere arrivano in BER oltre che in DER (lunghezze indefinite,
# OCTET STRING spezzate in pezzi: le producono vari programmi di firma), a
# volte codificate in base64, a volte firmate due volte (un .p7m dentro un
# .p7m). Tutti e quattro i casi sono gestiti; tutto il resto è un ValueError.

#: 1.2.840.113549.1.7.2 (signedData) e 1.2.840.113549.1.7.1 (data), codificati.
_OID_SIGNED_DATA = bytes.fromhex("2a864886f70d010702")
_OID_DATA = bytes.fromhex("2a864886f70d010701")
#: Firme annidate (un .p7m firmato di nuovo) che si aprono una dentro l'altra.
_MAX_NESTED_SIGNATURES = 4


def _as_der(data: bytes) -> bytes:
    """I byte della busta: binari, o base64 con o senza intestazioni PEM."""
    stripped = data.strip()
    if stripped[:1] == b"\x30":
        return data
    text = re.sub(rb"^-----[^\r\n]*", b"", stripped, flags=re.MULTILINE)
    try:
        return base64.b64decode(text.translate(None, b" \t\r\n\v\f"), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(".p7m: né una busta binaria né base64") from exc


def _signed_content(der: bytes) -> bytes:
    root = tlv(der, 0, len(der))
    if root.tag != 0x30:
        raise ValueError(".p7m: la radice non è una SEQUENCE")
    parts = children(der, root, 0)
    if len(parts) < 2 or parts[0].tag != 0x06 or der[parts[0].start:parts[0].end] != _OID_SIGNED_DATA:
        raise ValueError(".p7m: non è una busta PKCS#7 signedData")
    if parts[1].tag != 0xA0:
        raise ValueError(".p7m: manca il contenuto della busta")
    signed_data = children(der, parts[1], 1)
    if not signed_data or signed_data[0].tag != 0x30:
        raise ValueError(".p7m: SignedData non valido")
    fields = children(der, signed_data[0], 2)
    encap = next((f for f in fields[2:3] if f.tag == 0x30), None)
    if encap is None:
        raise ValueError(".p7m: manca encapContentInfo")
    inner = children(der, encap, 3)
    if not inner or inner[0].tag != 0x06:
        raise ValueError(".p7m: encapContentInfo senza tipo")
    explicit = next((c for c in inner[1:] if c.tag == 0xA0), None)
    if explicit is None:
        raise ValueError(".p7m: firma staccata, il documento non è dentro la busta")
    payload = children(der, explicit, 4)
    if not payload:
        raise ValueError(".p7m: contenuto firmato vuoto")
    return octets(der, payload[0], 5)


def is_p7m(data: bytes) -> bool:
    """Whether ``data`` is a PKCS#7 signedData envelope this module can open."""
    try:
        _signed_content(_as_der(data))
    except ValueError:
        return False
    return True


def extract_p7m(data: bytes) -> bytes:
    """The document inside a CAdES ``.p7m``, **without verifying the signature**.

    Accepts DER or BER, binary or base64 (with or without PEM armour), and
    opens envelopes signed more than once until it finds something that is not
    another envelope::

        xml = extract_p7m(Path("IT01234567890_abc12.xml.p7m").read_bytes())
        invoice = parse_invoice(xml)

    Standard library only. Signature, certificate and chain are NOT checked:
    see the comment above this function for why, and do not present the
    result as "verified".

    :raises ValidationError: (and :class:`ValueError`) not a signedData envelope,
        a detached signature (the document is not inside), or a malformed structure.
    """
    try:
        content = _signed_content(_as_der(data))
    except ValueError as exc:
        raise _BrokenEnvelope(str(exc)) from exc
    for _ in range(_MAX_NESTED_SIGNATURES):
        try:
            content = _signed_content(_as_der(content))
        except ValueError:
            return content
    raise _BrokenEnvelope(".p7m: troppe firme annidate")


def unwrap_signed_file(filename: str, data: bytes) -> tuple[str, bytes]:
    """``("X.xml.p7m", envelope)`` → ``("X.xml", xml)``; anything else unchanged.

    Decides on the content, not only on the name: a ``.p7m`` that is not an
    envelope raises, and an ``.xml`` that is one is opened.
    """
    name = filename or ""
    if name.lower().endswith(".p7m"):
        return name[:-4], extract_p7m(data)
    if is_p7m(data):
        return name, extract_p7m(data)
    return name, data


def _load_p12(p12: bytes | str | os.PathLike, passphrase: str | bytes | None):
    """Load (private_key, certificate, additional_certs) from P12 bytes or path."""
    try:
        from cryptography.hazmat.primitives.serialization import pkcs12
    except ImportError as exc:  # pragma: no cover
        raise SigningUnavailable(
            "la firma CAdES richiede 'cryptography': pip install einvoice[signing]"
        ) from exc

    p12_bytes = Path(p12).read_bytes() if isinstance(p12, (str, os.PathLike)) else p12
    pw = passphrase.encode("utf-8") if isinstance(passphrase, str) else passphrase
    if pw == b"":
        pw = None
    try:
        key, cert, extra = pkcs12.load_key_and_certificates(p12_bytes, pw)
    except Exception as exc:
        raise ValueError(f"PKCS#12 non valido o passphrase errata: {exc}") from exc
    if key is None or cert is None:
        raise ValueError("il PKCS#12 non contiene chiave privata + certificato")
    return key, cert, extra or []


def _today_utc() -> date:
    """Today, on the clock the certificate's validity is written in.

    ``valid_from`` / ``valid_until`` are read in UTC. Comparing them with
    ``date.today()`` — the *local* date — made every answer wrong by a day for
    the hours in which the two dates differ: in Italy, between midnight and one
    (two in summer) a certificate expiring "today" was already expired, and
    ``days_until_expiry()`` was off by one. It showed up as a test that failed
    only when run just after midnight.
    """
    return datetime.now(UTC).date()


@dataclass(frozen=True)
class SigningCertificate:
    """What a PKCS#12 archive actually contains, without signing anything.

    A signing certificate has an expiry date, and a signature made with an
    expired one is refused downstream while looking perfectly fine locally —
    the configuration was valid the day it was saved. Anything that stores a
    P12 should read :attr:`valid_until` and warn before that day arrives.
    """

    subject: str
    issuer: str
    serial_number: str
    valid_from: date
    valid_until: date

    def is_expired(self, *, on: date | None = None) -> bool:
        return (on or _today_utc()) > self.valid_until

    def is_not_yet_valid(self, *, on: date | None = None) -> bool:
        return (on or _today_utc()) < self.valid_from

    def days_until_expiry(self, *, on: date | None = None) -> int:
        """Negative once expired."""
        return (self.valid_until - (on or _today_utc())).days

    def expires_within(self, days: int, *, on: date | None = None) -> bool:
        """True when renewal should already be under way (expired counts)."""
        return self.days_until_expiry(on=on) <= days


def _validity(cert: Any) -> tuple[datetime, datetime]:
    """The first and the last instant of a certificate, in UTC."""
    return cert.not_valid_before_utc, cert.not_valid_after_utc


def inspect_p12(
    p12: bytes | str | os.PathLike,
    passphrase: str | bytes | None = None,
) -> SigningCertificate:
    """Open a PKCS#12 archive and describe its certificate. Signs nothing.

    This is the supported way to validate signing credentials when they are
    configured, rather than discovering at the first real invoice that the
    passphrase was wrong::

        try:
            cert = inspect_p12(archive, passphrase)
        except SigningUnavailable:
            ...   # cannot check here; the extra is not installed
        except ValueError as exc:
            ...   # the archive or the passphrase is wrong — refuse it

        if cert.expires_within(30):
            warn(f"il certificato scade il {cert.valid_until}")

    :raises ValueError: the archive is not a valid PKCS#12, the passphrase is
        wrong, or it carries no private key + certificate pair.
    :raises SigningUnavailable: the ``[signing]`` extra is not installed.
    """
    _, cert, _ = _load_p12(p12, passphrase)
    first, last = _validity(cert)
    return SigningCertificate(
        subject=cert.subject.rfc4514_string(),
        issuer=cert.issuer.rfc4514_string(),
        serial_number=format(cert.serial_number, "x"),
        valid_from=first.date(),
        valid_until=last.date(),
    )


def sign_cades(
    xml_bytes: bytes,
    p12: bytes | str | os.PathLike,
    passphrase: str | bytes | None = None,
) -> bytes:
    """Sign a FatturaPA XML: the bytes of the ``.xml.p7m`` file.

    CAdES Baseline B with the XML inside, byte for byte, the signer's
    certificate and the chain found in the archive.

    :param xml_bytes: the FatturaPA XML exactly as it will be transmitted.
    :param p12: PKCS#12 archive as bytes, or a filesystem path to it.
    :param passphrase: P12 passphrase (``None``/empty for unprotected archives).
    :raises ValueError: nothing to sign, an archive that does not open, a key that
        is neither RSA nor EC, a certificate outside its validity (SdI would
        refuse the file with 00100, days later).
    :raises SigningUnavailable: the ``[signing]`` extra is not installed.
    """
    from ._cades import envelope

    if not xml_bytes:
        raise ValueError("xml_bytes vuoto: niente da firmare")
    key, cert, chain = _load_p12(p12, passphrase)
    now = datetime.now(UTC)
    first, last = _validity(cert)
    if not first <= now <= last:
        raise ValueError(
            f"certificato di firma {'scaduto' if now > last else 'non ancora valido'}: "
            f"vale dal {first:%d/%m/%Y} al {last:%d/%m/%Y}")
    from cryptography.hazmat.primitives.serialization import Encoding

    return envelope(xml_bytes, key, cert.public_bytes(Encoding.DER),
                    [ca.public_bytes(Encoding.DER) for ca in chain], now)


class P12Signer:
    """:class:`einvoice.transport.Signer`-protocol adapter around :func:`sign_cades`.

    Plug it into :class:`~einvoice.engine.EInvoiceEngine` (``signer=``) to get
    render → sign → transmit in one pass::

        engine = EInvoiceEngine(renderer, transport, signer=P12Signer("cert.p12", "pw"))
    """

    def __init__(self, p12: bytes | str | os.PathLike, passphrase: str | bytes | None = None):
        self._p12 = p12
        self._passphrase = passphrase

    def sign(self, content: bytes, *, filename: str) -> tuple[bytes, str]:
        return sign_cades(content, self._p12, self._passphrase), sign_filename(filename)
