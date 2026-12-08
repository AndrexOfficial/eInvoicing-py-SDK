"""Lazy-httpx HTTP helper for the network transports.

``httpx`` is optional (``pip install einvoice[providers]``): imported only when a
transport actually performs I/O, so the core + file export work without it.

Three rules live here, so that no transport has to remember them:

* **A request that may have reached the server is never sent twice by us.**
  Only ``GET`` / ``HEAD`` are retried. A ``POST`` that uploads an invoice and
  loses its answer may well have been accepted: sending it again is how one
  sale becomes two invoices. When the outcome of a write is unknown the error
  says so (``status="unknown"``), so the caller checks before resending
  instead of treating it as a failure.
* **Secrets never travel inside an error.** The ``Authorization`` value, an API
  key header and any password/token field of the request are scrubbed from
  the message and from ``raw`` before the exception leaves this module: those
  objects end up in logs, in audit trails and in API responses of the products.
* **Every call has a timeout** (the transport's ``config.timeout``) and
  redirects are not followed: a 30x pointing elsewhere would otherwise carry
  the credentials to a host nobody configured.
"""
from __future__ import annotations

import asyncio
import json as _json
import re
import secrets as _secrets
from decimal import Decimal
from typing import Any

from ..errors import EInvoiceError, ProviderError

#: Methods that can be repeated without changing anything on the server.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
#: Answers that mean "try again later" rather than "no".
RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
#: Two more attempts after the first, a short pause in between.
DEFAULT_RETRIES = 2
_BACKOFF_SECONDS = (0.5, 1.5)
#: A ``Retry-After`` beyond this is not waited for inside a request.
_MAX_RETRY_AFTER = 5.0
#: The pause between attempts (a name of its own so a test can skip it).
_sleep = asyncio.sleep

#: Request fields whose value is a secret, whatever the vendor calls them.
_SECRET_FIELD = re.compile(
    r"pass(word)?|secret|token|api[_-]?key|apikey|credential|authorization|pin",
    re.IGNORECASE,
)
#: Headers that carry a credential. Broad on purpose: a vendor's own header
#: (``Ocp-Apim-Subscription-Key``, ``X-Auth``) is a credential too, and masking
#: a harmless value costs nothing.
_SECRET_HEADER = re.compile(r"authorization|key|token|secret|auth|session|cookie|signature",
                            re.IGNORECASE)
_MASK = "***"


def _import_httpx():
    try:
        import httpx
    except ModuleNotFoundError as exc:  # pragma: no cover
        raise EInvoiceError(
            "httpx non installato — `pip install einvoice[providers]` per i transport di rete."
        ) from exc
    return httpx


def _secret_values(headers: dict | None, payload: Any) -> list[str]:
    """Every value in this request that must not be repeated back."""
    found: list[str] = []
    for name, value in (headers or {}).items():
        if _SECRET_HEADER.search(str(name)) and value:
            text = str(value)
            found.append(text)
            # "Bearer abc" and "Basic abc": the token alone is the secret too.
            _, _, token = text.partition(" ")
            if token:
                found.append(token)
    if isinstance(payload, dict):
        for name, value in payload.items():
            if _SECRET_FIELD.search(str(name)) and isinstance(value, str | bytes) and value:
                found.append(value.decode() if isinstance(value, bytes) else value)
    # Longest first, so a token that contains a shorter secret is masked whole.
    return sorted({s for s in found if len(s) >= 4}, key=len, reverse=True)


def redact(text: str, secrets: list[str]) -> str:
    """``text`` with every secret replaced by ``***``."""
    for secret in secrets:
        text = text.replace(secret, _MASK)
    return text


def _redact_raw(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {k: _redact_raw(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_raw(v, secrets) for v in value]
    return value


def json_bytes(payload: Any) -> bytes:
    """``payload`` as JSON with every :class:`~decimal.Decimal` written as the
    exact number it is.

    ``json`` cannot write a ``Decimal`` and the usual way around it, ``float``,
    is the one way money must never travel: 1234567890.12345678 leaves as
    1234567890.1234567. Each amount goes in as a unique placeholder string and
    comes out as its digits, unquoted.
    """
    numbers: dict[str, str] = {}
    salt = _secrets.token_hex(8)

    def default(value: Any) -> str:
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError(f"importo non finito: {value}")
            token = f"__einvoice_decimal_{salt}_{len(numbers)}__"
            numbers[token] = format(value + Decimal("0"), "f")
            return token
        raise TypeError(f"{type(value).__name__} non serializzabile in JSON")

    text = _json.dumps(payload, default=default, ensure_ascii=False)
    for token, digits in numbers.items():
        text = text.replace(f'"{token}"', digits)
    return text.encode("utf-8")


#: Hosts where plain ``http://`` stays on this machine (a local bridge, a test).
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def require_tls(url: str) -> None:
    """Refuse to send a credential to ``url`` unless it travels over TLS.

    A ``base_url`` typed as ``http://`` (or a preset host overridden by hand)
    sent the API key, the password or the bearer token in clear text, readable
    by anything on the way. Loopback addresses are the one exception: the
    traffic never leaves the machine.
    """
    from urllib.parse import urlsplit

    from ..errors import ProviderConfigError

    parts = urlsplit(url)
    if parts.scheme.lower() == "https":
        return
    if parts.scheme.lower() == "http" and (parts.hostname or "").lower() in _LOOPBACK:
        return
    raise ProviderConfigError(
        f"Credenziali verso un indirizzo senza TLS ({parts.scheme or '?'}://{parts.hostname or ''}): "
        "serve https://. Correggere il base_url del trasporto.")


def _retry_after(resp: Any) -> float | None:
    value = (resp.headers.get("Retry-After") or "").strip()
    if value.isdigit():
        return min(float(value), _MAX_RETRY_AFTER)
    return None


def _outcome_unknown(httpx: Any, exc: Exception) -> bool:
    """True when the request may have been received before the failure.

    A refused or timed-out *connection* means nothing was sent. Anything after
    that — a write that stalled, an answer that never came, a connection cut
    mid-response — leaves the server's side of the story unknown.
    """
    sent_nothing = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                    httpx.UnsupportedProtocol, httpx.InvalidURL)
    return not isinstance(exc, sent_nothing)


async def request_json(
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    json: Any = None,
    data: Any = None,
    content: bytes | None = None,
    params: dict | None = None,
    timeout: float = 30.0,
    retries: int | None = None,
    client: Any = None,
) -> dict:
    """One HTTP exchange with a JSON answer, under the rules of this module.

    ``retries`` defaults to :data:`DEFAULT_RETRIES` for idempotent methods and
    is forced to ``0`` for every other one. ``client`` lets a test (or a host
    that pools connections) pass its own ``httpx.AsyncClient``.
    """
    httpx = _import_httpx()
    verb = method.upper()
    secrets = _secret_values(headers, json if json is not None else data)
    if secrets:
        require_tls(url)
    attempts = 1 + (0 if verb not in IDEMPOTENT_METHODS else
                    (DEFAULT_RETRIES if retries is None else max(0, retries)))
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
    try:
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                resp = await client.request(verb, url, headers=headers, json=json, data=data,
                                            content=content, params=params)
            except httpx.HTTPError as exc:
                if not last:
                    await _sleep(_BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)])
                    continue
                unknown = verb not in IDEMPOTENT_METHODS and _outcome_unknown(httpx, exc)
                detail = redact(f"{type(exc).__name__}: {exc}", secrets)
                if unknown:
                    raise ProviderError(
                        f"Esito sconosciuto della chiamata {verb} {url}: {detail}. La richiesta "
                        "potrebbe essere arrivata: verificare lo stato prima di ritrasmettere.",
                        status="unknown",
                        raw={"url": url, "method": verb, "outcome": "unknown"},
                    ) from None
                raise ProviderError(f"Errore di rete verso {url}: {detail}",
                                    raw={"url": url, "method": verb}) from None
            if resp.status_code in RETRYABLE_STATUS and not last:
                await _sleep(_retry_after(resp) or
                                    _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)])
                continue
            break
    finally:
        if own_client:
            await client.aclose()

    if resp.status_code >= 400:
        body = redact(resp.text[:1000], secrets)
        raise ProviderError(
            f"HTTP {resp.status_code} da {url}: {body[:300]}",
            status="error",
            raw={"status_code": resp.status_code, "body": body},
        )
    try:
        parsed = resp.json()
    except ValueError:
        return {"_raw_text": redact(resp.text, secrets)}
    if not isinstance(parsed, dict):
        return {"data": parsed}
    return parsed


__all__ = ["request_json", "redact", "json_bytes", "require_tls", "IDEMPOTENT_METHODS", "RETRYABLE_STATUS",
           "DEFAULT_RETRIES"]
