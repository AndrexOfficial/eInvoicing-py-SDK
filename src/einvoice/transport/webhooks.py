"""Verificare che una notifica arrivi dal fornitore, prima di leggerla.

L'indirizzo che riceve le notifiche è pubblico: chiunque lo conosca può scrivere
«fattura consegnata». Si verifica il corpo **com'è arrivato**, in byte, prima di
qualunque lettura::

    from einvoice.transport.webhooks import verify_webhook

    async def notifications(request):
        try:
            verified = verify_webhook("billit", body=await request.body(),
                                      headers=request.headers, secret=SECRET)
        except WebhookRejected:
            return Response(status_code=401)
        notification = transport.parse_notification(verified.json())

Come si firma lo dice il preset (:attr:`~einvoice.transport.presets.model.ProviderPreset.webhook_signature`),
con la pagina del fornitore. Chi non documenta una firma non si può verificare: lì
la notifica vale come un avviso, e lo stato si rilegge con ``fetch_status``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..errors import EInvoiceError, ProviderConfigError, WebhookRejected
from .presets import PROVIDER_PRESETS
from .presets.facts import WebhookSignature
from .presets.model import ProviderPreset

__all__ = ["VerifiedWebhook", "verify_webhook", "WebhookRejected"]

#: Lo scarto fra due orologi ammesso sulle scadenze di un gettone, in secondi.
_CLOCK_SKEW = 60
_EPOCH = re.compile(r"[0-9]{9,11}")

Secret = str | bytes


@dataclass(frozen=True)
class VerifiedWebhook:
    """Una notifica che ha passato la verifica."""

    body: bytes = field(repr=False)
    #: L'orario firmato, quando il fornitore lo manda.
    signed_at: datetime | None = None
    #: Ciò che dice il gettone (``jwt-es256``): ``jti`` è l'identificativo del
    #: messaggio, da ricordare per scartare un doppione.
    claims: Mapping[str, Any] = field(default_factory=dict)

    def json(self) -> dict[str, Any]:
        """Il contenuto, per ``parse_notification``.

        :raises WebhookRejected: non è un oggetto JSON.
        """
        try:
            found = json.loads(self.body)
        except (ValueError, RecursionError) as exc:  # migliaia di «[» uno dentro l'altro
            raise WebhookRejected(f"notifica non leggibile: {exc}") from None
        if not isinstance(found, dict):
            raise WebhookRejected("notifica non leggibile: serve un oggetto JSON")
        return found


def verify_webhook(provider: str | ProviderPreset | WebhookSignature, *, body: bytes,
                   headers: Mapping[str, str] | Iterable[tuple[str, str]],
                   secret: Secret | Sequence[Secret] | None = None, audience: str | None = None,
                   now: datetime | None = None) -> VerifiedWebhook:
    """La notifica, se la firma è del fornitore.

    :param provider: la chiave del preset, il preset, o la regola di firma.
    :param body: il corpo grezzo. Un JSON riletto e riscritto non è lo stesso.
    :param headers: le intestazioni della richiesta; maiuscole e minuscole non
        contano.
    :param secret: il segreto concordato col fornitore. Durante un cambio si
        passano tutti e due.
    :param audience: con ``jwt-es256``, l'indirizzo del proprio endpoint com'è
        scritto nella sottoscrizione.
    :param now: l'ora da usare, per le prove.
    :raises WebhookRejected: firma assente, sbagliata o troppo vecchia.
    :raises ProviderConfigError: il fornitore non documenta una firma, o manca
        ciò che serve a verificarla.
    """
    if not isinstance(body, bytes | bytearray):
        raise TypeError("verify_webhook vuole il corpo grezzo della richiesta, in byte: un JSON già "
                        "letto non ha più la forma che è stata firmata.")
    rule, name = _rule(provider)
    clock = now or datetime.now(UTC)
    value = _header(headers, rule.header)
    if rule.algorithm == "jwt-es256":
        return VerifiedWebhook(bytes(body), claims=_verified_claims(rule, name, value, audience, clock))
    secrets = _secrets(secret, name)
    if rule.algorithm == "shared-secret":
        if not _any_equal([_after_prefix(rule, value)], secrets):
            raise WebhookRejected(f"{name}: il segreto della notifica non è quello concordato")
        return VerifiedWebhook(bytes(body))
    stamp, given = _signature_parts(rule, name, value, headers)
    signed = _bytes(rule.signed_content.replace("{timestamp}", stamp)).replace(b"{body}", bytes(body))
    if rule.encoding == "hex":
        given = [g.lower() for g in given]
    if not _any_equal(given, [_digest(rule, key, signed) for key in secrets]):
        raise WebhookRejected(f"{name}: la firma non corrisponde al contenuto. Se il segreto è giusto, "
                              "controllare che il corpo sia quello grezzo della richiesta.")
    # L'orario si guarda dopo la firma: prima, è solo un numero scritto da chiunque.
    return VerifiedWebhook(bytes(body), signed_at=_fresh(rule, name, stamp, clock) if stamp else None)


def _rule(provider: str | ProviderPreset | WebhookSignature) -> tuple[WebhookSignature, str]:
    if isinstance(provider, WebhookSignature):
        return provider, provider.header
    preset = provider if isinstance(provider, ProviderPreset) else PROVIDER_PRESETS.get(str(provider).lower())
    if preset is None:
        raise ProviderConfigError(f"fornitore {provider!r} sconosciuto")
    if preset.webhook_signature is None:
        where = f" ({preset.webhook_docs_url})" if preset.webhook_docs_url else ""
        raise ProviderConfigError(
            f"{preset.name} non documenta una firma delle notifiche{where}. Usarle solo come avviso e "
            "rileggere lo stato con fetch_status; la regola di firma avuta dal fornitore si può passare "
            "come WebhookSignature.")
    return preset.webhook_signature, preset.name


def _header(headers: Mapping[str, str] | Iterable[tuple[str, str]], name: str) -> str:
    """Il valore di un'intestazione. Due valori diversi non dicono quale
    guarderà chi viene dopo, quindi nessuno dei due."""
    pairs = headers.items() if isinstance(headers, Mapping) else headers
    found = {str(value) for key, value in pairs if str(key).lower() == name.lower()}
    if not found:
        raise WebhookRejected(f"manca l'intestazione {name}")
    if len(found) > 1:
        raise WebhookRejected(f"l'intestazione {name} c'è più volte, con valori diversi")
    return found.pop().strip()


def _after_prefix(rule: WebhookSignature, value: str) -> str:
    size = len(rule.prefix)
    if value[:size].casefold() != rule.prefix.casefold():
        raise WebhookRejected(f"l'intestazione {rule.header} non comincia per {rule.prefix!r}")
    return value[size:].strip()


def _secrets(secret: Secret | Sequence[Secret] | None, name: str) -> list[bytes]:
    given = [secret] if isinstance(secret, str | bytes) else list(secret or ())
    if not given or not all(given):
        # Una variabile d'ambiente vuota farebbe passare una firma fatta con
        # la chiave vuota.
        raise ProviderConfigError(f"{name}: serve il segreto delle notifiche, e non può essere vuoto")
    return [s.encode("utf-8") if isinstance(s, str) else bytes(s) for s in given]


def _signature_parts(rule: WebhookSignature, name: str, value: str,
                     headers: Mapping[str, str] | Iterable[tuple[str, str]]) -> tuple[str, list[str]]:
    """L'orario come è scritto e le firme date (più d'una durante un cambio di
    segreto)."""
    stamp = _header(headers, rule.timestamp_header) if rule.timestamp_header else ""
    if not rule.signature_field:
        return stamp, [_after_prefix(rule, value)]
    pairs = [part.strip().partition("=") for part in value.split(",")]
    signatures = [v for k, _, v in pairs if k == rule.signature_field]
    if rule.timestamp_field:
        stamps = [v for k, _, v in pairs if k == rule.timestamp_field]
        if len(stamps) != 1:
            raise WebhookRejected(f"{name}: {rule.header} non porta l'orario {rule.timestamp_field!r}")
        stamp = stamps[0]
    if not signatures:
        raise WebhookRejected(f"{name}: {rule.header} non porta la firma {rule.signature_field!r}")
    return stamp, signatures


def _digest(rule: WebhookSignature, key: bytes, signed: bytes) -> bytes:
    digest = hmac.new(key, signed, getattr(hashlib, rule.algorithm.removeprefix("hmac-"))).digest()
    return digest.hex().encode("ascii") if rule.encoding == "hex" else base64.b64encode(digest)


def _any_equal(given: Sequence[str], expected: Sequence[bytes]) -> bool:
    """Confronti a tempo costante, tutti: quale sia stato giusto non si vede."""
    found = False
    for mine in expected:
        for theirs in given:
            found |= hmac.compare_digest(_bytes(theirs), mine)
    return found


def _bytes(text: str) -> bytes:
    """Un'intestazione può portare byte che non sono UTF-8: è una firma
    sbagliata, non un errore di chi la riceve."""
    return text.encode("utf-8", "surrogatepass")


def _fresh(rule: WebhookSignature, name: str, stamp: str, clock: datetime) -> datetime:
    """L'orario firmato, se non è troppo lontano: una notifica vera, copiata e
    rimandata domani, ha ancora la firma giusta."""
    if not _EPOCH.fullmatch(stamp):
        raise WebhookRejected(f"{name}: orario {stamp[:20]!r} non leggibile")
    signed_at = datetime.fromtimestamp(int(stamp), UTC)
    if abs((clock - signed_at).total_seconds()) > rule.tolerance:
        raise WebhookRejected(f"{name}: notifica firmata il {signed_at:%Y-%m-%d %H:%M:%S} UTC, oltre i "
                              f"{rule.tolerance} secondi ammessi")
    return signed_at


# ── i gettoni firmati (ES256, RFC 7518 §3.4) ───────────────────────────────


def _verified_claims(rule: WebhookSignature, name: str, value: str, audience: str | None,
                     clock: datetime) -> dict[str, Any]:
    if not audience:
        raise ProviderConfigError(
            f"{name}: serve audience=, l'indirizzo del proprio endpoint. Il gettone non copre il contenuto: "
            "senza questo controllo ne basterebbe uno mandato a un altro iscritto.")
    try:
        head, payload, signature = _after_prefix(rule, value).split(".")
        header, claims = json.loads(_segment(head)), json.loads(_segment(payload))
        raw = _segment(signature)
    except (ValueError, RecursionError):
        raise WebhookRejected(f"{name}: il gettone non si legge") from None
    if not isinstance(header, dict) or header.get("alg") != "ES256" or not isinstance(claims, dict):
        raise WebhookRejected(f"{name}: il gettone non è firmato con ES256")
    if not _es256(rule.public_key, f"{head}.{payload}".encode("ascii"), raw):
        raise WebhookRejected(f"{name}: la firma del gettone non è del fornitore")
    _check_claims(rule, name, claims, audience, clock.timestamp())
    return claims


def _segment(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def _es256(public_key: str, signed: bytes, signature: bytes) -> bool:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise EInvoiceError("cryptography non installato: `pip install einvoice[signing]` per verificare "
                            "le notifiche firmate con una chiave pubblica.") from exc
    key = serialization.load_pem_public_key(public_key.encode("ascii"))
    if not isinstance(key, ec.EllipticCurvePublicKey) or len(signature) != 64:
        return False
    der = encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big"))
    try:
        key.verify(der, signed, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False
    return True


def _check_claims(rule: WebhookSignature, name: str, claims: Mapping[str, Any], audience: str,
                  clock: float) -> None:
    """Chi l'ha emesso, per chi, e fino a quando."""
    if rule.issuer and claims.get("iss") != rule.issuer:
        raise WebhookRejected(f"{name}: il gettone non è emesso da {rule.issuer}")
    meant = claims.get("aud")
    if audience not in (meant if isinstance(meant, list) else [meant]):
        raise WebhookRejected(f"{name}: il gettone è per un altro endpoint, non per {audience}")
    expires, issued = claims.get("exp"), claims.get("iat")
    if not isinstance(expires, int | float) or expires < clock - _CLOCK_SKEW:
        raise WebhookRejected(f"{name}: il gettone è scaduto")
    if isinstance(issued, int | float) and issued > clock + _CLOCK_SKEW:
        raise WebhookRejected(f"{name}: il gettone è emesso nel futuro")
