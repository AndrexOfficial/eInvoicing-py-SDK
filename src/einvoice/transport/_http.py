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
* **Un indirizzo si mostra senza parametri e senza password**, negli errori e nella riga che
  ``httpx`` scrive nei log per ogni richiesta: fra i parametri può esserci una partita IVA o un
  nome utente, e c'è chi scrive ``https://utente:password@…``.
* **Every call has a timeout** (the transport's ``config.timeout``) and
  redirects are not followed: a 30x pointing elsewhere would otherwise carry
  the credentials to a host nobody configured.
* **``Retry-After`` si rispetta.** Un'attesa breve si fa qui, una lunga torna a
  chi chiama (:attr:`~einvoice.errors.ProviderError.retry_after`). Una lettura
  con un ``429`` senza attesa si ripete due volte; non dove insistere allunga il
  blocco (``insist=False``: Aruba).

L'errore dice che cosa è successo con la sua classe (:mod:`einvoice.errors`).
"""
from __future__ import annotations

import asyncio
import json as _json
import logging
import re
import secrets as _secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any, TypedDict, Unpack

from ..errors import (
    CredentialsRejected,
    DocumentRejected,
    EInvoiceError,
    OutcomeUnknown,
    ProviderError,
    ProviderUnreachable,
    RateLimited,
)
from ._address import shown_address, without_login
from ._fields import identifier, read_path
from .wire import NETWORK, Wire

#: Methods that can be repeated without changing anything on the server.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
#: Answers that mean "try again later" rather than "no".
RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
#: Un intermediario che non ha avuto risposta dal servizio: la richiesta può
#: essere arrivata (i 52x sono di Cloudflare).
_GATEWAY_STATUS = frozenset({502, 504, 520, 522, 524})
#: Il servizio si è rotto mentre lavorava, e non dice a che punto (RFC 9110
#: §15.6.1): il documento può essere già registrato.
_BROKEN_STATUS = 500
#: Il servizio dice di non aver preso niente.
_UNAVAILABLE_STATUS = frozenset({408, 503, 521, 523, 525, 526, 530})
#: La risposta a un invio che parla del documento.
_REFUSED_STATUS = frozenset({400, 409, 413, 415, 422})
#: Redirect che chiedono di rifare la stessa richiesta altrove: qui non è stata
#: presa. Un 302 e un 303 possono invece essere la risposta a un invio riuscito.
_MOVED_STATUS = frozenset({301, 307, 308})
#: Two more attempts after the first, a short pause in between.
DEFAULT_RETRIES = 2
_BACKOFF_SECONDS = (0.5, 1.5)
#: A ``Retry-After`` beyond this is not waited for inside a request.
_MAX_RETRY_AFTER = 5.0
#: The pause between attempts (a name of its own so a test can skip it).
_sleep = asyncio.sleep

#: Che cosa succede a chi legge una risposta di una forma che nessuna pagina
#: descrive: un numero dove c'era un oggetto, un campo che manca.
ODD_ANSWER = (AttributeError, LookupError, TypeError, ValueError, ArithmeticError, RecursionError)

#: Request fields whose value is a secret, whatever the vendor calls them.
_SECRET_FIELD = re.compile(
    r"pass(word)?|secret|token|api[_-]?key|apikey|credential|authorization"
    # «pin» è una parola a sé (``pin``, ``pin_code``, ``userPin``), non un pezzo di «shipping».
    r"|(?<![a-z])pin(?![a-z])|(?-i:[a-z]P(?:in|IN)(?![a-z]))",
    re.IGNORECASE,
)
#: Headers that carry a credential. Broad on purpose: a vendor's own header
#: (``Ocp-Apim-Subscription-Key``, ``X-Auth``) is a credential too, and masking
#: a harmless value costs nothing.
_SECRET_HEADER = re.compile(r"authorization|key|token|secret|auth|session|cookie|signature",
                            re.IGNORECASE)
#: Intestazioni che non portano mai una credenziale, e la lunghezza da cui le
#: altre si mascherano.
_PLAIN_HEADERS = frozenset({"accept", "accept-language", "content-type", "user-agent", "soapaction"})
_LONG_VALUE = 12
_MASK = "***"
_PAGE = re.compile(r"<(!doctype\s+)?html\b", re.IGNORECASE)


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
        text = str(value or "")
        # Un nome che non dice niente (``cpro-account``) può portare un segreto:
        # un valore lungo si maschera comunque.
        if _SECRET_HEADER.search(str(name)) or (len(text) >= _LONG_VALUE
                                                and str(name).lower() not in _PLAIN_HEADERS):
            found.append(text)
            # "Bearer abc" and "Basic abc": the token alone is the secret too.
            _, _, token = text.partition(" ")
            if token:
                found.append(token)
    found.extend(_secret_fields(payload))
    # Longest first, so a token that contains a shorter secret is masked whole.
    return sorted({s for s in found if len(s) >= 4}, key=len, reverse=True)


def _secret_fields(payload: Any) -> Iterator[str]:
    """I valori dei campi segreti del corpo, a ogni profondità."""
    if isinstance(payload, list | tuple):
        for item in payload:
            yield from _secret_fields(item)
    if not isinstance(payload, dict):
        return
    for name, value in payload.items():
        if isinstance(value, dict | list | tuple):
            yield from _secret_fields(value)
        elif isinstance(value, str | bytes) and _SECRET_FIELD.search(str(name)):
            yield value.decode("utf-8", "replace") if isinstance(value, bytes) else value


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


#: Una richiesta del pacchetto è in corso: ciò che ``httpx`` scrive adesso parla di lei.
_SENDING: ContextVar[bool] = ContextVar("einvoice_http_sending", default=False)
_PARAMETERS = re.compile(r"(https?://[^\s?\"]+)\?[^\s\"]*")


class _ShortAddress(logging.Filter):
    """La riga di ``httpx`` senza i parametri dell'indirizzo, né chi accede scritto dentro. Le
    richieste degli altri restano intere."""

    def filter(self, record: logging.LogRecord) -> bool:
        if _SENDING.get():
            record.msg, record.args = without_login(_PARAMETERS.sub(r"\1", record.getMessage())), ()
        return True


_SHORT_ADDRESS = _ShortAddress()


@contextmanager
def _logged_short() -> Iterator[None]:
    logging.getLogger("httpx").addFilter(_SHORT_ADDRESS)  # aggiungerlo due volte non fa niente
    mark = _SENDING.set(True)
    try:
        yield
    finally:
        _SENDING.reset(mark)


def retry_after(resp: Any) -> float | None:
    """I secondi di ``Retry-After``, scritto come numero o come data (RFC 9110
    §10.2.3). ``None`` = assente o illeggibile."""
    value = (resp.headers.get("Retry-After") or "").strip()
    if re.fullmatch(r"\d{1,9}", value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


def _pause_before_retry(resp: Any, attempt: int, *, insist: bool) -> float | None:
    """Quanto aspettare prima di ripetere una lettura, ``None`` = non ripeterla."""
    if resp.status_code not in RETRYABLE_STATUS:
        return None
    wait = retry_after(resp)
    if wait is not None:
        return wait if wait <= _MAX_RETRY_AFTER else None
    return _backoff(attempt) if insist or resp.status_code != 429 else None


def _backoff(attempt: int) -> float:
    return _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]


def _outcome_unknown(httpx: Any, exc: Exception) -> bool:
    """True when the request may have been received before the failure.

    A refused or timed-out *connection* means nothing was sent. Anything after
    that — a write that stalled, an answer that never came, a connection cut
    mid-response — leaves the server's side of the story unknown.
    """
    sent_nothing = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                    httpx.UnsupportedProtocol, httpx.InvalidURL)
    return not isinstance(exc, sent_nothing)


@dataclass
class _Call:
    """Una richiesta, con ciò che serve a spiegarne l'esito."""

    verb: str
    url: str
    #: È l'accesso: nessun documento viaggia, quindi l'esito non è mai «forse».
    access: bool
    secrets: list[str] = field(default_factory=list)
    #: Come si legge il corpo di un errore di questo fornitore.
    explain: Callable[[Any], str] | None = None
    #: La richiesta porta un documento. Aprire una sessione scrive e non ne porta.
    document: bool = True
    #: Un ``429`` che non dice quanto aspettare si può ripetere.
    insist: bool = True

    @property
    def shown(self) -> str:
        """L'indirizzo che un errore mostra."""
        return shown_address(self.url)

    @property
    def sends(self) -> bool:
        return self.verb not in IDEMPOTENT_METHODS and not self.access and self.document

    def lost(self, httpx: Any, exc: Exception) -> ProviderError:
        """Nessuna risposta."""
        detail = redact(f"{type(exc).__name__}: {exc}", self.secrets)
        raw = {"url": self.shown, "method": self.verb}
        if self.sends and _outcome_unknown(httpx, exc):
            return OutcomeUnknown(
                f"Esito sconosciuto della chiamata {self.verb} {self.shown}: {detail}. La richiesta "
                "potrebbe essere arrivata: verificare lo stato prima di ritrasmettere.", raw=raw)
        note = "" if self.verb in IDEMPOTENT_METHODS else (
            ". L'accesso non è riuscito: nessun documento è partito." if self.access
            else ". Nessun documento è partito.")
        return ProviderUnreachable(f"Errore di rete verso {self.shown}: {detail}{note}", raw=raw)

    def refused(self, resp: Any) -> ProviderError:
        """Una risposta che non è un sì."""
        code, wait = resp.status_code, retry_after(resp)
        # Prima si mascherano i segreti e poi si taglia: di un segreto tagliato a
        # metà resterebbe l'inizio.
        text = redact(resp.text, self.secrets)[:1000]
        said = redact(self._explained(resp), self.secrets)[:600] or text[:300]
        raw: dict[str, Any] = {"status_code": code, "body": text}
        message = f"HTTP {code} da {self.shown}: {said}"
        if wait is not None:
            raw["retry_after"] = wait
            message += f" (riprovare fra {wait:.0f} s)"
        if code == 429 or (code == 403 and wait is not None):
            return RateLimited(message, raw=raw, retry_after=wait)
        if code in (401, 403, 407) or (self.access and code == 400):
            return CredentialsRejected(message, raw=raw)
        if self.sends and (code in _GATEWAY_STATUS or code == _BROKEN_STATUS):
            why = ("il servizio non ha risposto al suo intermediario" if code in _GATEWAY_STATUS
                   else f"il servizio si è interrotto: {said}")
            return OutcomeUnknown(
                f"Esito sconosciuto della chiamata {self.verb} {self.shown}: HTTP {code}, {why}. La "
                "richiesta potrebbe essere stata presa: verificare lo stato prima di ritrasmettere.",
                raw=raw, retry_after=wait)
        if code in _GATEWAY_STATUS | _UNAVAILABLE_STATUS:
            return ProviderUnreachable(message, raw=raw, retry_after=wait)
        if code in _REFUSED_STATUS and self.sends:
            return DocumentRejected(message, raw=raw)
        return ProviderError(message, raw=raw)

    def _explained(self, resp: Any) -> str:
        """Il corpo dell'errore, letto come lo scrive il fornitore. Vuoto se ha
        un'altra forma: allora vale il testo com'è, e l'esito resta quello."""
        if self.explain is None:
            return ""
        try:
            return self.explain(resp)
        except ODD_ANSWER:
            return ""

    def moved(self, resp: Any) -> ProviderError:
        """Un redirect: non si segue mai, porterebbe altrove le credenziali."""
        code = resp.status_code
        where = redact(str(resp.headers.get("Location") or "?"), self.secrets)[:200]
        raw = {"status_code": code, "location": where}
        message = f"HTTP {code} da {self.shown}: rimanda a {where}, e un redirect non si segue."
        if self.sends and code not in _MOVED_STATUS:
            return OutcomeUnknown(message + " La richiesta potrebbe essere stata presa: verificare "
                                  "lo stato prima di ritrasmettere.", raw=raw)
        return ProviderError(message + " Correggere l'indirizzo del trasporto.", raw=raw)


async def request(
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    json: Any = None,
    data: Any = None,
    content: bytes | None = None,
    files: Any = None,
    params: dict | None = None,
    timeout: float = 30.0,
    retries: int | None = None,
    client: Any = None,
    wire: Wire | None = None,
    access: bool = False,
    explain: Callable[[Any], str] | None = None,
    keep: Callable[[Any], bool] | None = None,
    document: bool = True,
    insist: bool = True,
) -> Any:
    """One HTTP exchange under the rules of this module: the ``2xx`` answer, or
    the :class:`~einvoice.errors.ProviderError` that says what happened.

    ``retries`` defaults to :data:`DEFAULT_RETRIES` for idempotent methods and
    is forced to ``0`` for every other one. ``client`` lets a test (or a host
    that pools connections) pass its own ``httpx.AsyncClient``. ``wire`` apre
    la connessione quando ``client`` manca: un adattatore passa ``self.wire``.
    ``access=True`` è la chiamata di accesso: se la risposta si perde nessun
    documento è partito. ``document=False`` è una scrittura senza documento
    (l'apertura di una sessione). ``explain`` legge il corpo di un errore;
    ``keep`` riconosce una risposta da restituire anche con uno stato d'errore
    (un ``Fault`` SOAP). ``insist=False`` non ripete un ``429`` senza attesa.
    """
    httpx = _import_httpx()
    verb = method.upper()
    call = _Call(verb, url, access, _secret_values(headers, json if json is not None else data), explain,
                 document, insist)
    if call.secrets:
        require_tls(url)
    attempts = 1 + (0 if verb not in IDEMPOTENT_METHODS else
                    (DEFAULT_RETRIES if retries is None else max(0, retries)))
    body = {"json": json, "data": data, "content": content, "files": files}
    sent = {"headers": headers, "params": params, **{k: v for k, v in body.items() if v is not None}}
    own_client = client is None
    if own_client:
        client = (wire or NETWORK).http(timeout=timeout)
    try:
        resp = await _exchange(httpx, client, call, attempts, sent)
    finally:
        if own_client:
            await client.aclose()
    if resp.status_code < 300 or (keep is not None and keep(resp)):
        return resp
    raise call.refused(resp) if resp.status_code >= 400 else call.moved(resp)


async def _exchange(httpx: Any, client: Any, call: _Call, attempts: int, sent: dict[str, Any]) -> Any:
    """La risposta, dopo i tentativi che questa richiesta ammette."""
    for attempt in range(attempts):
        last = attempt == attempts - 1
        if hasattr(client, "attempt"):  # il client del cancello
            client.attempt, client.sends = attempt + 1, call.sends
        try:
            with _logged_short():
                resp = await client.request(call.verb, call.url, **sent)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            if last or isinstance(exc, httpx.UnsupportedProtocol | httpx.InvalidURL):
                raise call.lost(httpx, exc) from None
            await _sleep(_backoff(attempt))
            continue
        pause = None if last else _pause_before_retry(resp, attempt, insist=call.insist)
        if pause is None:
            return resp
        await _sleep(pause)
    raise AssertionError("nessun tentativo")  # pragma: no cover — attempts è almeno 1


class RequestOptions(TypedDict, total=False):
    """Gli argomenti facoltativi di :func:`request`."""

    headers: dict | None
    json: Any
    data: Any
    content: bytes | None
    files: Any
    params: dict | None
    timeout: float
    retries: int | None
    client: Any
    wire: Wire | None
    access: bool
    explain: Callable[[Any], str] | None
    keep: Callable[[Any], bool] | None
    document: bool
    insist: bool


def json_answer(resp: Any) -> dict | None:
    """Il corpo JSON come dizionario (un elenco sta sotto ``data``), ``None``
    se non è JSON."""
    try:
        parsed = resp.json()
    except (ValueError, RecursionError):  # migliaia di «[» uno dentro l'altro
        return None
    return parsed if isinstance(parsed, dict) else {"data": parsed}


async def request_json(method: str, url: str, *, read: Callable[[Any], dict | None] = json_answer,
                       **options: Unpack[RequestOptions]) -> dict:
    """:func:`request` with a JSON answer, always as a ``dict``.

    A list comes back under ``data``; a body that is not JSON under
    ``_raw_text``, with the secrets of the request masked. ``read`` legge la
    risposta di chi non parla solo JSON.
    """
    resp = await request(method, url, **options)
    answer = read(resp)
    if answer is not None:
        return answer
    body = options.get("json") if options.get("json") is not None else options.get("data")
    return {"_raw_text": redact(resp.text, _secret_values(options.get("headers"), body))}


def require_api(name: str, resp: dict) -> dict:
    """``resp``, se non è una pagina web. Un sito risponde 200 a qualunque
    percorso: preso per un sì, un indirizzo sbagliato sembrerebbe giusto.

    :raises ProviderError: la risposta è una pagina.
    """
    if _PAGE.search(str(resp.get("_raw_text") or "")[:1000]):
        raise ProviderError(f"{name}: risponde una pagina web, non l'API. Controllare l'indirizzo.", raw=resp)
    return resp


def require_receipt(name: str, resp: dict, provider_id: Any, *, plain: bool = False) -> str | None:
    """L'identificativo che il fornitore ha dato al documento, come testo.

    Una risposta che non è dell'API (la pagina di un filtro, un corpo tagliato)
    non è un «sì»: il documento può essere arrivato oppure no. ``plain`` ammette
    un servizio che risponde solo una parola («OK»), come faceva la 0.12.

    :raises OutcomeUnknown: la risposta non si legge e non porta un id.
    """
    found = identifier(provider_id)
    if found is not None:
        return found
    text = str(resp.get("_raw_text") or "").strip()
    if text and not (plain and not text.startswith("<")):
        raise OutcomeUnknown(
            f"{name}: la risposta all'invio non è quella dell'API e non porta un identificativo. Il "
            "documento potrebbe essere arrivato: verificare prima di ritrasmettere.",
            raw={"body": resp["_raw_text"][:1000]})
    return None


def require_list(name: str, resp: dict, path: str, field: str) -> list[dict]:
    """Le voci che la risposta a una ricerca porta a ``path``; ``field`` è un
    campo che hanno sempre.

    Una risposta che non è dell'API non dice «non c'è»: presa per tale farebbe
    rimandare una fattura già arrivata.

    :raises ProviderError: l'elenco manca, o le voci sono altro.
    """
    listed = read_path(resp, path)
    found = [item for item in listed if isinstance(item, dict)] if isinstance(listed, list) else []
    if not isinstance(listed, list) or (listed and not any(read_path(i, field) is not None for i in found)):
        raise ProviderError(f"{name}: la risposta alla ricerca non porta l'elenco dei documenti, e non dice se "
                            "questo è arrivato. Riprovare prima di ritrasmettere.", raw=resp)
    return found


__all__ = ["request", "request_json", "json_answer", "RequestOptions", "require_api", "require_receipt",
           "require_list", "redact", "json_bytes", "require_tls", "retry_after", "IDEMPOTENT_METHODS", "ODD_ANSWER",
           "RETRYABLE_STATUS", "DEFAULT_RETRIES"]
