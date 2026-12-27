"""La crittografia di KSeF: il token e la chiave di sessione cifrati per il
Ministero (RSA-OAEP), la fattura cifrata per la sessione (AES-256-CBC).

``cryptography`` (extra ``signing``) si importa solo quando serve.
"""
from __future__ import annotations

import base64
import hashlib
import os

from ..errors import ProviderError, SigningUnavailable

__all__ = ["encrypt_ksef_token", "encrypt_session_key", "aes_encrypt", "aes_decrypt", "new_session_key"]


def _crypto():
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, padding
        from cryptography.hazmat.primitives.asymmetric import ec, rsa
        from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ModuleNotFoundError as exc:  # pragma: no cover — exercised without extras
        raise SigningUnavailable(
            "cryptography non installato — `pip install einvoice[signing]` per KSeF") from exc
    return {"x509": x509, "hashes": hashes, "padding": padding, "ec": ec, "rsa": rsa,
            "asym": asym_padding, "dss": decode_dss_signature, "Cipher": Cipher,
            "algorithms": algorithms, "modes": modes}


def _oaep_encrypt(data: bytes, certificate_der: bytes) -> bytes:
    """RSAES-OAEP with SHA-256 and MGF1-SHA-256 (``sesja-interaktywna.md``)."""
    c = _crypto()
    public_key = c["x509"].load_der_x509_certificate(certificate_der).public_key()
    if not isinstance(public_key, c["rsa"].RSAPublicKey):
        raise ProviderError("KSeF: la chiave pubblica del Ministero non è RSA")
    return public_key.encrypt(data, c["asym"].OAEP(
        mgf=c["asym"].MGF1(algorithm=c["hashes"].SHA256()),
        algorithm=c["hashes"].SHA256(), label=None))


def encrypt_ksef_token(token: str, timestamp_ms: int, certificate_der: bytes) -> str:
    """``encryptedToken`` of ``POST /auth/ksef-token``: ``token|timestampMs``
    encrypted for the Ministry's ``KsefTokenEncryption`` key, Base64."""
    plain = f"{token}|{timestamp_ms}".encode()
    return base64.b64encode(_oaep_encrypt(plain, certificate_der)).decode("ascii")


def new_session_key() -> tuple[bytes, bytes]:
    """A fresh 256-bit AES key and 128-bit IV. A new pair per session is what
    the guide recommends («rekomendowane jest użycie nowo wygenerowanego
    klucza dla każdej sesji»)."""
    return os.urandom(32), os.urandom(16)


def encrypt_session_key(key: bytes, certificate_der: bytes) -> str:
    """``encryptedSymmetricKey``: the AES key for ``SymmetricKeyEncryption``."""
    return base64.b64encode(_oaep_encrypt(key, certificate_der)).decode("ascii")


def aes_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """AES-256-CBC with PKCS#7 padding — how the invoice travels."""
    c = _crypto()
    padder = c["padding"].PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    encryptor = c["Cipher"](c["algorithms"].AES(key), c["modes"].CBC(iv)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def aes_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """The inverse of :func:`aes_encrypt` (KSeF also returns encrypted
    packages; and it is how the tests prove what was sent)."""
    c = _crypto()
    decryptor = c["Cipher"](c["algorithms"].AES(key), c["modes"].CBC(iv)).decryptor()
    padded = decryptor.update(data) + decryptor.finalize()
    unpadder = c["padding"].PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _sha256_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")
