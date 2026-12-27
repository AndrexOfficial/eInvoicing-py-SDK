"""Le chiavi del KSeF simulato: il posto del Ministero nella cifratura.

Il vero KSeF pubblica due certificati e tiene per sé le chiavi private: con una
legge il token, con l'altra la chiave AES della sessione. Qui la coppia è una
sola, nasce la prima volta che serve e muore col processo. Ciò che l'adattatore
cifra viene decifrato davvero, con codice suo: un errore di cifratura si vede
come lo si vedrebbe a Varsavia.
"""
from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from ...errors import SigningUnavailable
from ..model import SimResponse, decode_base64

__all__ = ["MinistryKeys", "ministry_keys", "read_encryption", "aes_open", "aes_seal", "sha256_base64",
           "VALID_FROM", "VALID_TO"]

#: L'adattatore confronta la validità con l'orologio vero, non con quello del
#: simulatore: l'intervallo li deve contenere tutti e due.
VALID_FROM = datetime(2020, 1, 1, tzinfo=UTC)
VALID_TO = datetime(2099, 12, 31, tzinfo=UTC)
_SUBJECT = "einvoice simulator (not the Ministry of Finance)"


def sha256_base64(content: bytes) -> str:
    return base64.b64encode(hashlib.sha256(content).digest()).decode("ascii")


def _modules() -> tuple[Any, Any, Any]:
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
    except ModuleNotFoundError as exc:
        raise SigningUnavailable("cryptography non installato: `pip install einvoice[signing]`. "
                                 "Il KSeF simulato decifra davvero ciò che riceve.") from exc
    return x509, hashes, padding


@dataclass(frozen=True)
class MinistryKeys:
    """Un certificato e la sua chiave privata."""

    #: Il certificato in DER, base64.
    certificate: str
    certificate_id: str
    #: Il ``publicKeyId``: 44 caratteri, come nell'OpenAPI.
    key_id: str
    private_key: Any

    def open(self, value: Any) -> bytes | None:
        """Decifra un campo ``encrypted…`` (RSA-OAEP, SHA-256, MGF1-SHA-256);
        ``None`` se non è stato cifrato per questa chiave."""
        sealed = decode_base64(value)
        if sealed is None:
            return None
        _x509, hashes, padding = _modules()
        try:
            opened = self.private_key.decrypt(sealed, padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        except ValueError:
            return None
        return bytes(opened)


@lru_cache(maxsize=1)
def ministry_keys() -> MinistryKeys:
    """La coppia di questo processo.

    :raises SigningUnavailable: manca ``cryptography``.
    """
    x509, hashes, _padding = _modules()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, _SUBJECT)])
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(VALID_FROM).not_valid_after(VALID_TO).sign(key, hashes.SHA256()))
    der = certificate.public_bytes(serialization.Encoding.DER)
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return MinistryKeys(certificate=base64.b64encode(der).decode("ascii"),
                        certificate_id=sha256_base64(der), key_id=sha256_base64(public),
                        private_key=key)


def read_encryption(sealed: Any, refuse: Callable[..., SimResponse]) -> tuple[bytes | None, bytes] | SimResponse:
    """La chiave AES e il vettore di un campo ``encryption`` (``EncryptionInfo``), o il
    rifiuto di KSeF. La chiave è ``None`` se non si decifra: quello lo dirà lo stato."""
    iv = decode_base64(sealed.get("initializationVector")) if isinstance(sealed, dict) else None
    if not isinstance(sealed, dict) or iv is None or len(iv) != 16:
        return refuse(21405, "encryption: wymagany wektor inicjalizujący (16 bajtów).")
    if sealed.get("publicKeyId") not in (None, ministry_keys().key_id):
        return refuse(21470, f"Klucz o identyfikatorze {sealed['publicKeyId']} nie jest wspierany.")
    key = ministry_keys().open(sealed.get("encryptedSymmetricKey"))
    return (key if key and len(key) == 32 else None), iv


def aes_seal(content: bytes, key: bytes, iv: bytes) -> bytes:
    """Cifra una parte di un pacchetto (AES-256-CBC, PKCS#7)."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    padder = PKCS7(128).padder()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(padder.update(content) + padder.finalize()) + encryptor.finalize()


def aes_open(sealed: bytes, key: bytes, iv: bytes) -> bytes | None:
    """Decifra una fattura (AES-256-CBC, PKCS#7); ``None`` se la chiave, l'IV o il
    riempimento non tornano."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(sealed) + decryptor.finalize()
        unpadder = PKCS7(128).unpadder()
        return unpadder.update(padded) + unpadder.finalize()
    except ValueError:
        return None
