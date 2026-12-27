"""La busta CAdES Baseline B (ETSI EN 319 122-1) attorno a un file.

È la firma che SdI ammette per un ``.p7m`` (specifiche tecniche SdI 1.8.5 del
20/11/2026, §2.1): un CMS ``SignedData`` (RFC 5652) con il file dentro e, fra gli
attributi firmati, l'ora della firma e l'impronta del certificato
(``signing-certificate-v2``, RFC 5035). Il costruttore PKCS#7 di ``cryptography`` non
scrive quell'impronta: la busta si compone qui, l'operazione con la chiave resta alla
libreria.
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from ._asn1 import children, der, tlv

_SEQUENCE, _SET, _INTEGER, _OCTETS, _OID, _UTC_TIME, _GENERALIZED_TIME = (
    0x30, 0x31, 0x02, 0x04, 0x06, 0x17, 0x18)
#: Gli elementi numerati della busta: ``[0]`` e il ``directoryName`` ``[4]``.
_CONTEXT_0, _CONTEXT_4 = 0xA0, 0xA4
_NULL = bytes((0x05, 0x00))

_SIGNED_DATA = der(_OID, bytes.fromhex("2a864886f70d010702"))
_DATA = der(_OID, bytes.fromhex("2a864886f70d010701"))
_CONTENT_TYPE = der(_OID, bytes.fromhex("2a864886f70d010903"))
_MESSAGE_DIGEST = der(_OID, bytes.fromhex("2a864886f70d010904"))
_SIGNING_TIME = der(_OID, bytes.fromhex("2a864886f70d010905"))
_SIGNING_CERTIFICATE_V2 = der(_OID, bytes.fromhex("2a864886f70d010910022f"))
_SHA256 = der(_SEQUENCE, der(_OID, bytes.fromhex("608648016503040201")))
_RSA = der(_SEQUENCE, der(_OID, bytes.fromhex("2a864886f70d010101")), _NULL)
_ECDSA_SHA256 = der(_SEQUENCE, der(_OID, bytes.fromhex("2a8648ce3d040302")))


def _issuer_and_serial(certificate: bytes) -> tuple[bytes, bytes]:
    """The issuer's name and the serial number, as the certificate writes them:
    a name encoded again may differ in the types of its strings."""
    whole = tlv(certificate, 0, len(certificate))
    body = children(certificate, children(certificate, whole, 0)[0], 1)
    fields = [n for n in body if n.tag != _CONTEXT_0]      # the version, when there is one
    previous = body[0].next if len(fields) < len(body) else children(certificate, whole, 0)[0].start
    raw = []
    for node in fields[:3]:                                # serial, algorithm, issuer
        raw.append(certificate[previous:node.next])
        previous = node.next
    return raw[2], raw[0]


def _attribute(oid: bytes, value: bytes) -> bytes:
    return der(_SEQUENCE, oid, der(_SET, value))


def _time(when: datetime) -> bytes:
    """``UTCTime`` until 2049, then ``GeneralizedTime`` (RFC 5652 §11.3)."""
    if when.year < 2050:
        return der(_UTC_TIME, f"{when:%y%m%d%H%M%S}Z".encode())
    return der(_GENERALIZED_TIME, f"{when:%Y%m%d%H%M%S}Z".encode())


def _signed_attributes(content: bytes, certificate: bytes, when: datetime) -> bytes:
    """The four attributes of the baseline, in the order DER gives to a set."""
    issuer, serial = _issuer_and_serial(certificate)
    identified = der(
        _SEQUENCE, der(_OCTETS, hashlib.sha256(certificate).digest()),
        der(_SEQUENCE, der(_SEQUENCE, der(_CONTEXT_4, issuer)), serial))
    return b"".join(sorted((
        _attribute(_CONTENT_TYPE, _DATA),
        _attribute(_MESSAGE_DIGEST, der(_OCTETS, hashlib.sha256(content).digest())),
        _attribute(_SIGNING_TIME, _time(when)),
        _attribute(_SIGNING_CERTIFICATE_V2, der(_SEQUENCE, der(_SEQUENCE, identified))),
    )))


def _sign(key: Any, message: bytes) -> tuple[bytes, bytes]:
    """The algorithm and the signature of ``message``."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

    if isinstance(key, rsa.RSAPrivateKey):
        return _RSA, key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    if isinstance(key, ec.EllipticCurvePrivateKey):
        return _ECDSA_SHA256, key.sign(message, ec.ECDSA(hashes.SHA256()))
    raise ValueError("la chiave del certificato di firma deve essere RSA o EC")


def envelope(content: bytes, key: Any, certificate: bytes, chain: Iterable[bytes],
             when: datetime) -> bytes:
    """``content`` signed and enclosed: the DER of a ``.p7m`` file.

    ``certificate`` and ``chain`` are certificates in DER; ``when`` is the signing
    time, in UTC.
    """
    attributes = _signed_attributes(content, certificate, when)
    # RFC 5652 §5.4: the signature is on the SET, the file carries it as [0].
    algorithm, signature = _sign(key, der(_SET, attributes))
    issuer, serial = _issuer_and_serial(certificate)
    version = der(_INTEGER, bytes((1,)))
    signer = der(_SEQUENCE, version, der(_SEQUENCE, issuer, serial), _SHA256,
                 der(_CONTEXT_0, attributes), algorithm, der(_OCTETS, signature))
    signed_data = der(
        _SEQUENCE, version, der(_SET, _SHA256),
        der(_SEQUENCE, _DATA, der(_CONTEXT_0, der(_OCTETS, content))),
        der(_CONTEXT_0, *sorted({certificate, *chain})),
        der(_SET, signer))
    return der(_SEQUENCE, _SIGNED_DATA, der(_CONTEXT_0, signed_data))
