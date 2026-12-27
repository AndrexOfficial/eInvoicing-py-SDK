"""La firma delle notifiche, come la dichiara il preset.

Il segreto è ``credentials["webhook_secret"]`` del simulatore, o
:data:`DEFAULT_SECRET`; l'indirizzo che riceve è ``credentials["webhook_url"]``, o
:data:`DEFAULT_URL`. Per i fornitori che firmano con una chiave privata
(``jwt-es256``) il simulatore usa la sua: chi verifica mette
:func:`webhook_public_key` al posto della chiave pubblica del fornitore. Una
notifica simulata non passa mai una verifica fatta con la chiave vera.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime
from functools import lru_cache
from typing import Any

from ..errors import SigningUnavailable
from ..transport.presets.model import WebhookSignature

__all__ = ["DEFAULT_SECRET", "DEFAULT_URL", "signature_headers", "webhook_public_key"]

DEFAULT_SECRET = "simulator"
#: ``aud`` dei gettoni firmati quando nessuno dice chi li riceve.
DEFAULT_URL = "https://webhook.simulator.invalid/"


def signature_headers(rule: WebhookSignature | None, body: bytes, *, secret: str,
                      at: datetime, message_id: str = "", url: str = DEFAULT_URL) -> dict[str, str]:
    """Le intestazioni che firmano ``body``; vuoto se il fornitore non firma."""
    if rule is None:
        return {}
    if rule.algorithm == "shared-secret":
        return {rule.header: rule.prefix + secret}
    if rule.algorithm == "jwt-es256":
        return {rule.header: rule.prefix + _jwt(rule.issuer, url, at, message_id)}
    stamp = str(int(at.timestamp()))
    signed = rule.signed_content.replace("{timestamp}", stamp).encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), signed.replace(b"{body}", body),
                      getattr(hashlib, rule.algorithm.removeprefix("hmac-"))).digest()
    value = rule.prefix + (digest.hex() if rule.encoding == "hex"
                           else base64.b64encode(digest).decode("ascii"))
    if rule.signature_field:
        value = f"{rule.signature_field}={value}"
        if rule.timestamp_field:
            value = f"{rule.timestamp_field}={stamp},{value}"
    headers = {rule.header: value}
    if rule.timestamp_header:
        headers[rule.timestamp_header] = stamp
    return headers


# ── i gettoni firmati ──────────────────────────────────────────────────────


@lru_cache(maxsize=1)
def _key() -> Any:
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
    except ModuleNotFoundError as exc:
        raise SigningUnavailable("cryptography non installato: `pip install einvoice[signing]`. Questo "
                                 "fornitore firma le notifiche con una chiave privata.") from exc
    return ec.generate_private_key(ec.SECP256R1())


def webhook_public_key() -> str:
    """La chiave pubblica, in PEM, con cui si verificano i gettoni del simulatore.

    :raises SigningUnavailable: manca ``cryptography``.
    """
    key = _key()
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    pem: bytes = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    return pem.decode("ascii")


def _segment(content: bytes) -> str:
    return base64.urlsafe_b64encode(content).rstrip(b"=").decode("ascii")


def _jwt(issuer: str, audience: str, at: datetime, message_id: str) -> str:
    key = _key()
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    issued = int(at.timestamp())
    claims = {"iss": issuer, "aud": [audience], "jti": message_id, "iat": issued, "exp": issued + 3 * 3600}
    signed = ".".join(_segment(json.dumps(part, separators=(",", ":")).encode("utf-8"))
                      for part in ({"alg": "ES256", "typ": "JWT"}, claims))
    r, s = decode_dss_signature(key.sign(signed.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    return f"{signed}.{_segment(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
