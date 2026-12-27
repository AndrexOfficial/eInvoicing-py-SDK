"""WS-Security dalla parte di chi riceve: di chi è una chiamata, e se è arrivata com'era partita.

Scritto senza le funzioni dell'adattatore, che la forma canonica se la scrive da sé: qui la calcola
la libreria standard sul messaggio arrivato, e se quella era sbagliata la firma non torna. È la C14N
2.0, che per un elemento senza commenti e senza prefissi nei testi dà gli stessi byte dell'exclusive
C14N 1.0 chiesta da FACe.

Qui sta anche il certificato di comodo di chi prova senza averne uno.
"""
from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from xml.etree import ElementTree

from ..._xml import parse_untrusted
from ...errors import SigningUnavailable
from ..model import decode_base64
from .elements import child, text

__all__ = ["is_signed", "sample_archive"]

_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_DS = "http://www.w3.org/2000/09/xmldsig#"
_WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
_EXCLUSIVE = "http://www.w3.org/2001/10/xml-exc-c14n#"
#: Ciò che il manuale di FACe chiede (§4.2): il posto nella firma e l'algoritmo.
_ALGORITHMS = {
    ("CanonicalizationMethod",): _EXCLUSIVE,
    ("SignatureMethod",): f"{_DS}rsa-sha1",
    ("Reference", "Transforms", "Transform"): _EXCLUSIVE,
    ("Reference", "DigestMethod"): "http://www.w3.org/2001/04/xmlenc#sha256",
}
_SUBJECT = "einvoice simulator (not a qualified certificate)"


class _Part:
    """Scrive in forma canonica un solo elemento del messaggio, coi prefissi dichiarati sopra di lui."""

    def __init__(self, tag: str) -> None:
        self.written: list[str] = []
        self._tag, self._depth = tag, 0
        self._writer = ElementTree.C14NWriterTarget(self.written.append)

    def start_ns(self, prefix: str, uri: str) -> None:
        self._writer.start_ns(prefix, uri)

    def start(self, tag: str, attributes: dict[str, str]) -> None:
        if self._depth or tag == self._tag:
            self._depth += 1
            self._writer.start(tag, attributes)

    def data(self, content: str) -> None:
        if self._depth:
            self._writer.data(content)

    def end(self, tag: str) -> None:
        if self._depth:
            self._depth -= 1
            self._writer.end(tag)


def _canonical(message: bytes, tag: str) -> bytes:
    part = _Part(tag)
    parser = ElementTree.XMLParser(target=part)
    parser.feed(message)
    parser.close()
    return "".join(part.written).encode("utf-8")


def is_signed(message: bytes) -> bool:
    """La chiamata porta un certificato, e la firma di quel certificato copre il corpo.

    :raises SigningUnavailable: manca ``cryptography``.
    """
    try:
        root = parse_untrusted(message)
    except ElementTree.ParseError:
        return False
    security = child(root, "Header", "Security")
    token, signed = child(security, "BinarySecurityToken"), child(security, "Signature", "SignedInfo")
    used = child(security, "Signature", "KeyInfo", "SecurityTokenReference", "Reference")
    body, reference = child(root, "Body"), child(signed, "Reference")
    if token is None or signed is None or used is None or body is None or reference is None:
        return False
    if any((found := child(signed, *place)) is None or found.get("Algorithm") != wanted
           for place, wanted in _ALGORITHMS.items()):
        return False
    points_at = {used.get("URI"): token, reference.get("URI"): body}
    if len(points_at) != 2 or any(uri != f"#{found.get(f'{{{_WSU}}}Id')}" for uri, found in points_at.items()):
        return False
    digest = hashlib.sha256(_canonical(message, f"{{{_SOAP}}}Body")).digest()
    return text(reference, "DigestValue") == base64.b64encode(digest).decode("ascii") and _verifies(
        decode_base64(token.text), decode_base64(text(security, "Signature", "SignatureValue")),
        _canonical(message, f"{{{_DS}}}SignedInfo"))


def _crypto() -> tuple[Any, Any, Any]:
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
    except ModuleNotFoundError as exc:
        raise SigningUnavailable("cryptography non installato: `pip install einvoice[signing]`. Il simulatore "
                                 "controlla davvero la firma delle chiamate.") from exc
    return x509, hashes, padding


def _verifies(certificate: bytes | None, signature: bytes | None, content: bytes) -> bool:
    x509, hashes, padding = _crypto()
    from cryptography.exceptions import InvalidSignature

    try:
        key = x509.load_der_x509_certificate(certificate or b"").public_key()
        key.verify(signature or b"", content, padding.PKCS1v15(), hashes.SHA1())
    except (InvalidSignature, ValueError, TypeError, AttributeError):  # anche una chiave che non è RSA
        return False
    return True


@lru_cache(maxsize=1)
def _sample_pair() -> tuple[Any, Any]:
    x509, hashes, _padding = _crypto()
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, _SUBJECT)])
    return key, (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                 .public_key(key.public_key()).serial_number(1)
                 .not_valid_before(datetime(2020, 1, 1, tzinfo=UTC))
                 .not_valid_after(datetime(2099, 12, 31, tzinfo=UTC)).sign(key, hashes.SHA256()))


@lru_cache(maxsize=8)
def sample_archive(password: str) -> bytes:
    """Un PKCS#12 con un certificato autofirmato, che nasce e muore col processo: fuori dal simulatore
    non lo accetta nessuno.

    :raises SigningUnavailable: manca ``cryptography``.
    """
    key, certificate = _sample_pair()
    from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, pkcs12

    return pkcs12.serialize_key_and_certificates(
        b"simulator", key, certificate, None, BestAvailableEncryption(password.encode("utf-8")))
