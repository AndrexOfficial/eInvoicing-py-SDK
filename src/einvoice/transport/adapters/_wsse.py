"""Le buste SOAP 1.1 che dicono chi chiama con WS-Security 1.0: con una firma, o con utente e password.

La firma segue l'X.509 Token Profile e copre la forma canonica del corpo (exclusive C14N), che la
libreria standard non sa calcolare. Qui il corpo si scrive già in quella forma: gli spazi dei nomi
dichiarati dove servono e in ordine, nessun elemento abbreviato, i caratteri protetti come vuole la
norma. I byte firmati sono quelli che partono, e per firmarli basta ``cryptography``.

Gli algoritmi sono quelli che chiede FACe (manuale «SOAP Retrocompatible», §4.2, letto il
2026-12-26): RSA con SHA-1 per la firma, SHA-256 per l'impronta. L'esempio dello stesso manuale
porta SHA-1 in tutti e due i posti: vale il testo, che dice «se deberá emplear».
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from typing import Any
from xml.sax.saxutils import escape

from ...errors import ProviderConfigError, SigningUnavailable
from ...formats.base import xml_text
from ...xades import DS_NS, _load_p12
from .._fields import read_path

__all__ = ["Certificate", "blames_the_caller", "element", "open_certificate", "signed_envelope", "user_envelope"]

_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_OASIS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss"
_WSSE = f"{_OASIS}-wssecurity-secext-1.0.xsd"
_WSU = f"{_OASIS}-wssecurity-utility-1.0.xsd"
_X509 = f"{_OASIS}-x509-token-profile-1.0#X509v3"
_BASE64 = f"{_OASIS}-soap-message-security-1.0#Base64Binary"
_EXCLUSIVE = "http://www.w3.org/2001/10/xml-exc-c14n#"
_SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"
_RSA_SHA1 = f"{DS_NS}rsa-sha1"
#: Gli ``Id`` del corpo e del certificato. Valgono dentro un messaggio solo: possono essere fissi.
_BODY, _TOKEN = "body", "certificate"


@dataclass(frozen=True)
class Certificate:
    """Il certificato di chi chiama e la sua chiave."""

    der: bytes
    key: Any = field(repr=False)

    def sign(self, content: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        signature: bytes = self.key.sign(content, padding.PKCS1v15(), hashes.SHA1())
        return signature


def open_certificate(archive: bytes, password: str | None) -> Certificate:
    """Il certificato e la chiave di un PKCS#12.

    :raises ProviderConfigError: l'archivio non si apre, o la chiave non è RSA.
    :raises SigningUnavailable: manca ``cryptography``.
    """
    try:
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding
    except ImportError as exc:
        raise SigningUnavailable(
            "firmare le chiamate richiede 'cryptography': pip install einvoice[signing]") from exc
    try:
        key, certificate, _chain = _load_p12(archive, password)
    except ValueError as exc:
        raise ProviderConfigError(str(exc)) from exc
    if not isinstance(key, RSAPrivateKey):
        raise ProviderConfigError("la chiave del certificato non è RSA, e la firma delle chiamate la vuole")
    return Certificate(der=certificate.public_bytes(Encoding.DER), key=key)


def element(name: str, value: str) -> str:
    """Un elemento con un testo, nella forma canonica."""
    return f"<{name}>{escape(xml_text(value), {chr(13): '&#xD;'})}</{name}>"


def blames_the_caller(body: Any) -> bool:
    """Il ``Fault`` di questo corpo, letto come campi, dice che è sbagliata la chiamata (SOAP 1.1, §4.4.1): non
    ne è nato niente."""
    return str(read_path(body, "Fault.faultcode") or "").rpartition(":")[2].startswith("Client")


def user_envelope(content: str, username: str, password: str) -> bytes:
    """La busta con l'utente e la password in chiaro (UsernameToken Profile 1.0): a coprirli è il TLS.

    Sta su una riga sola e ha solo l'intestazione che dice chi chiama, come vuole e-Rechnung.gv.at.
    """
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><env:Envelope xmlns:env="{_SOAP}" xmlns:wsse="{_WSSE}"><env:Header>'
        f'<wsse:Security><wsse:UsernameToken>{element("wsse:Username", username)}'
        f'{element("wsse:Password", password)}</wsse:UsernameToken></wsse:Security></env:Header>'
        f"<env:Body>{content}</env:Body></env:Envelope>").encode()


def _base64(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


def _algorithm(name: str, uri: str) -> str:
    return f'<ds:{name} Algorithm="{uri}"></ds:{name}>'


def signed_envelope(content: str, certificate: Certificate) -> bytes:
    """La busta con ``content`` nel corpo, firmato.

    ``content`` è già in forma canonica: ogni prefisso dichiarato sull'elemento che lo usa, nessun
    ``<vuoto/>``, i testi scritti da :func:`element`.
    """
    body = (f'<soapenv:Body xmlns:soapenv="{_SOAP}" xmlns:wsu="{_WSU}" wsu:Id="{_BODY}">{content}'
            "</soapenv:Body>")
    signed_info = (
        f'<ds:SignedInfo xmlns:ds="{DS_NS}">{_algorithm("CanonicalizationMethod", _EXCLUSIVE)}'
        f'{_algorithm("SignatureMethod", _RSA_SHA1)}<ds:Reference URI="#{_BODY}"><ds:Transforms>'
        f'{_algorithm("Transform", _EXCLUSIVE)}</ds:Transforms>{_algorithm("DigestMethod", _SHA256)}'
        f'<ds:DigestValue>{_base64(hashlib.sha256(body.encode("utf-8")).digest())}</ds:DigestValue>'
        "</ds:Reference></ds:SignedInfo>")
    signature = _base64(certificate.sign(signed_info.encode("utf-8")))
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><soapenv:Envelope xmlns:soapenv="{_SOAP}"><soapenv:Header>'
        f'<wsse:Security xmlns:wsse="{_WSSE}" xmlns:wsu="{_WSU}" soapenv:mustUnderstand="1">'
        f'<wsse:BinarySecurityToken EncodingType="{_BASE64}" ValueType="{_X509}" wsu:Id="{_TOKEN}">'
        f'{_base64(certificate.der)}</wsse:BinarySecurityToken><ds:Signature xmlns:ds="{DS_NS}">{signed_info}'
        f'<ds:SignatureValue>{signature}</ds:SignatureValue><ds:KeyInfo><wsse:SecurityTokenReference>'
        f'<wsse:Reference URI="#{_TOKEN}" ValueType="{_X509}"/></wsse:SecurityTokenReference></ds:KeyInfo>'
        f"</ds:Signature></wsse:Security></soapenv:Header>{body}</soapenv:Envelope>").encode()
