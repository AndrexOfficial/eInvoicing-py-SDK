"""CAdES-style ``.p7m`` signing of FatturaPA XML with a PKCS#12 certificate.

SdI accepts FatturaPA either unsigned (via some intermediari) or signed
CAdES-BES (``.p7m``, DER PKCS#7 SignedData with the XML embedded — *attached*
signature) / XAdES-BES. This module produces the attached PKCS#7 SignedData
with SHA-256 using the ``cryptography`` library's PKCS7 API and a PKCS#12
(``.p12``/``.pfx``) certificate + private key.

Honest limitation
-----------------
``cryptography``'s :class:`PKCS7SignatureBuilder` emits standard CMS/PKCS#7
SignedData with the ``contentType`` / ``messageDigest`` / ``signingTime`` /
SMIME-capabilities authenticated attributes. **Full CAdES-BES per ETSI
EN 319 122-1 additionally requires the ``signing-certificate-v2`` (ESS)
signed attribute**, which the builder does not currently expose. In practice
SdI's validator accepts well-formed attached PKCS#7/CMS signatures made with
a *qualified* certificate, but for guaranteed ETSI compliance (and for
conservazione a norma) use an accredited signing service/HSM — or let the
conservazione/transmission provider (e.g. Aruba) re-sign. The certificate
must be a **qualified electronic-signature certificate** (firma qualificata,
eIDAS) issued to the person/entity signing the invoices; an ordinary TLS
certificate is not legally valid for SdI.

``cryptography`` is an optional dependency (``pip install einvoice[signing]``)
and is imported lazily so the core package stays zero-dependency.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from .errors import SigningUnavailable

__all__ = [
    "sign_cades", "sign_filename", "P12Signer",
    "SigningCertificate", "inspect_p12",
    "is_p7m", "extract_p7m", "unwrap_signed_file",
]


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
#: Oltre questa profondità un file non è una busta di firma, è un attacco.
_MAX_ASN1_DEPTH = 32
#: Firme annidate (un .p7m firmato di nuovo) che si aprono una dentro l'altra.
_MAX_NESTED_SIGNATURES = 4


class _Tlv:
    __slots__ = ("constructed", "end", "next", "start", "tag")

    def __init__(self, tag: int, constructed: bool, start: int, end: int, nxt: int):
        self.tag, self.constructed, self.start, self.end, self.next = tag, constructed, start, end, nxt


def _tlv(buf: bytes, pos: int, limit: int, depth: int = 0) -> _Tlv:
    """One BER element at ``pos``, without reading past ``limit``."""
    if depth > _MAX_ASN1_DEPTH:
        raise ValueError(".p7m: struttura ASN.1 troppo profonda")
    if pos + 2 > limit:
        raise ValueError(".p7m: file troncato")
    first = buf[pos]
    pos += 1
    if first & 0x1F == 0x1F:  # numero di tag su più byte
        while True:
            if pos >= limit:
                raise ValueError(".p7m: tag troncato")
            more = buf[pos] & 0x80
            pos += 1
            if not more:
                break
    if pos >= limit:
        raise ValueError(".p7m: lunghezza mancante")
    first_len = buf[pos]
    pos += 1
    constructed = bool(first & 0x20)
    if first_len == 0x80:  # lunghezza indefinita: fino ai due zeri di chiusura
        if not constructed:
            raise ValueError(".p7m: lunghezza indefinita su un elemento primitivo")
        cursor = pos
        while True:
            if cursor + 2 > limit:
                raise ValueError(".p7m: fine dei contenuti mancante")
            if buf[cursor] == 0 and buf[cursor + 1] == 0:
                return _Tlv(first, True, pos, cursor, cursor + 2)
            cursor = _tlv(buf, cursor, limit, depth + 1).next
    if first_len & 0x80:
        count = first_len & 0x7F
        if not 1 <= count <= 4 or pos + count > limit:
            raise ValueError(".p7m: lunghezza non valida")
        length = int.from_bytes(buf[pos:pos + count], "big")
        pos += count
    else:
        length = first_len
    end = pos + length
    if end > limit:
        raise ValueError(".p7m: un elemento dichiara più byte di quelli che ci sono")
    return _Tlv(first, constructed, pos, end, end)


def _children(buf: bytes, parent: _Tlv, depth: int) -> list[_Tlv]:
    out: list[_Tlv] = []
    cursor = parent.start
    while cursor < parent.end:
        child = _tlv(buf, cursor, parent.end, depth + 1)
        out.append(child)
        cursor = child.next
    return out


def _octets(buf: bytes, node: _Tlv, depth: int) -> bytes:
    """Il contenuto di un OCTET STRING, anche spezzato in pezzi (BER)."""
    if node.tag == 0x04:
        return buf[node.start:node.end]
    if node.tag == 0x24:
        return b"".join(_octets(buf, c, depth + 1) for c in _children(buf, node, depth))
    raise ValueError(".p7m: il contenuto firmato non è un OCTET STRING")


def _as_der(data: bytes) -> bytes:
    """I byte della busta: binari, o base64 con o senza intestazioni PEM."""
    stripped = data.strip()
    if stripped[:1] == b"\x30":
        return data
    import base64
    import binascii

    text = stripped
    if text.startswith(b"-----BEGIN"):
        lines = [ln for ln in text.splitlines() if ln and not ln.startswith(b"-----")]
        text = b"".join(lines)
    try:
        return base64.b64decode(b"".join(text.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(".p7m: né una busta binaria né base64") from exc


def _signed_content(der: bytes) -> bytes:
    root = _tlv(der, 0, len(der))
    if root.tag != 0x30:
        raise ValueError(".p7m: la radice non è una SEQUENCE")
    parts = _children(der, root, 0)
    if len(parts) < 2 or parts[0].tag != 0x06 or der[parts[0].start:parts[0].end] != _OID_SIGNED_DATA:
        raise ValueError(".p7m: non è una busta PKCS#7 signedData")
    if parts[1].tag != 0xA0:
        raise ValueError(".p7m: manca il contenuto della busta")
    signed_data = _children(der, parts[1], 1)
    if not signed_data or signed_data[0].tag != 0x30:
        raise ValueError(".p7m: SignedData non valido")
    fields = _children(der, signed_data[0], 2)
    encap = next((f for f in fields[2:3] if f.tag == 0x30), None)
    if encap is None:
        raise ValueError(".p7m: manca encapContentInfo")
    inner = _children(der, encap, 3)
    if not inner or inner[0].tag != 0x06:
        raise ValueError(".p7m: encapContentInfo senza tipo")
    explicit = next((c for c in inner[1:] if c.tag == 0xA0), None)
    if explicit is None:
        raise ValueError(".p7m: firma staccata, il documento non è dentro la busta")
    payload = _children(der, explicit, 4)
    if not payload:
        raise ValueError(".p7m: contenuto firmato vuoto")
    return _octets(der, payload[0], 5)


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

    :raises ValueError: not a signedData envelope, a detached signature (the
        document is not inside), or a malformed structure.
    """
    content = _signed_content(_as_der(data))
    for _ in range(_MAX_NESTED_SIGNATURES):
        try:
            content = _signed_content(_as_der(content))
        except ValueError:
            return content
    raise ValueError(".p7m: troppe firme annidate")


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


def _as_date(value: datetime) -> date:
    """Certificate validity is UTC; a local-time reading is off by a day."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).date()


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
    return SigningCertificate(
        subject=cert.subject.rfc4514_string(),
        issuer=cert.issuer.rfc4514_string(),
        serial_number=format(cert.serial_number, "x"),
        valid_from=_as_date(getattr(cert, "not_valid_before_utc", None) or cert.not_valid_before),
        valid_until=_as_date(getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after),
    )


def sign_cades(
    xml_bytes: bytes,
    p12: bytes | str | os.PathLike,
    passphrase: str | bytes | None = None,
) -> bytes:
    """Sign FatturaPA XML → DER PKCS#7 SignedData with embedded content.

    Produces an *attached* signature (the XML travels inside the envelope,
    as SdI requires for ``.p7m``), SHA-256 digest, signer certificate and any
    CA chain from the P12 included. ``PKCS7Options.Binary`` prevents any
    S/MIME line-ending canonicalization so the XML bytes are embedded verbatim.

    See the module docstring for the ETSI CAdES-BES caveat.

    :param xml_bytes: the FatturaPA XML exactly as it will be transmitted.
    :param p12: PKCS#12 archive as bytes, or a filesystem path to it.
    :param passphrase: P12 passphrase (``None``/empty for unprotected archives).
    :returns: DER-encoded PKCS#7 SignedData bytes (save as ``*.xml.p7m``).
    """
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.serialization import pkcs7
    except ImportError as exc:  # pragma: no cover
        raise SigningUnavailable(
            "la firma CAdES richiede 'cryptography': pip install einvoice[signing]"
        ) from exc

    if not xml_bytes:
        raise ValueError("xml_bytes vuoto: niente da firmare")

    key, cert, extra_certs = _load_p12(p12, passphrase)

    builder = (
        pkcs7.PKCS7SignatureBuilder()
        .set_data(xml_bytes)
        .add_signer(cert, key, hashes.SHA256())
    )
    for ca in extra_certs:
        builder = builder.add_certificate(ca)
    return builder.sign(
        serialization.Encoding.DER,
        [pkcs7.PKCS7Options.Binary],  # attached (content embedded), no MIME canonicalization
    )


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
