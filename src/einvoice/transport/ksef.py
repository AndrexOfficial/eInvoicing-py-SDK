"""KSeF 2.0 transport — sending an FA(3) invoice to the Polish system.

The flow, every step from the Ministry of Finance's API (OpenAPI 2.10.1, read
on 08/12/2026 at
``https://api{,-demo,-test}.ksef.mf.gov.pl/docs/v2/openapi.json``) and its
integrator guide https://github.com/CIRFMF/ksef-docs («KSeF 2.0 – Przewodnik
dla Integratorów», 05/05/2026). Version 2.11.1, in force everywhere since
22/12/2026, names none of these calls among its changes (``api-changelog.md``
of the guide, read on 26/12/2026):

1. ``POST /auth/challenge`` → ``challenge`` and ``timestampMs``;
2. ``GET /security/public-key-certificates`` → the Ministry's X.509
   certificates, one for ``KsefTokenEncryption``, one for
   ``SymmetricKeyEncryption``;
3. ``POST /auth/ksef-token`` with ``{token}|{timestampMs}`` encrypted with
   **RSA-OAEP, SHA-256, MGF1-SHA-256**, Base64 → ``referenceNumber`` and an
   ``authenticationToken``;
4. ``GET /auth/rev2/{referenceNumber}`` until ``status.code`` is 200 (100 =
   in progress);
5. ``POST /auth/token/redeem`` → ``accessToken`` (minutes) and
   ``refreshToken`` (up to 7 days); ``POST /auth/token/refresh`` renews the
   first with the second;
6. ``POST /sessions/online`` with ``formCode`` ``FA (3)``/``1-0E``/``FA`` and a
   fresh **AES-256** key encrypted with RSA-OAEP SHA-256, plus its 16-byte IV;
7. ``POST /sessions/online/{ref}/invoices`` with the invoice encrypted
   **AES-256-CBC, PKCS#7**, the SHA-256 (Base64) and size of both the plain and
   the encrypted file → the invoice's ``referenceNumber``;
8. ``POST /sessions/online/{ref}/close`` — starts the session UPO;
9. ``GET /sessions/{ref}/invoices/{invoiceRef}`` → status (100/150 pending,
   200 accepted with the **KSeF number**, 4xx refused, 440 duplicate);
   ``…/upo`` → the UPO (Urzędowe Poświadczenie Odbioru) as XML.

The invoices suppliers send are listed and downloaded by :mod:`._ksef_inbox`,
or received in one encrypted package by :mod:`._ksef_export`.

Only the KSeF-token authentication is implemented. The XAdES alternative —
an ``AuthTokenRequest`` signed with a qualified certificate, the trusted
profile or a KSeF certificate — needs XML canonicalisation and an XAdES
signer, which the package does not ship; the first token is generated once in
the Ministry's taxpayer application (see the setup guide of the ``ksef``
preset). Until when a token lets you in is in ``docs/KSEF.md``.

``httpx`` (extra ``providers``) and ``cryptography`` (extra ``signing``) are
imported inside the functions that use them: the core stays dependency-free.

    from einvoice.transport import TransportConfig, get_transport

    t = get_transport("ksef", TransportConfig(
        name="ksef", api_key=token, company_id="5260001246",
        extra={"environment": "test"}))
    result = await t.transmit(rendered, invoice)     # provider_id = session/invoice
    status = await t.fetch_status(result.provider_id)  # status.sdi_id = KSeF number
    upo = await t.fetch_upo(result.provider_id)
    async for received in t.received(since=date(2026, 12, 1)):  # the purchases
        archive(received.filename, received.content)
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import quote

from ..errors import (
    CredentialsRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
)
from ..errors import EInvoiceError as EInvoiceError
from ..errors import SigningUnavailable as SigningUnavailable
from ..formats.base import RenderedDocument
from ..formats.ksef import FA3_FORM_CODE, KSEF_QR_HOSTS, ksef_invoice_hash
from ..models import Invoice
from ._fields import identifier, read_path
from ._http import IDEMPOTENT_METHODS as IDEMPOTENT_METHODS
from ._http import ODD_ANSWER, _import_httpx, request, require_list
from ._ksef_crypto import (
    _crypto,
    _sha256_b64,
    aes_decrypt,
    aes_encrypt,
    encrypt_ksef_token,
    encrypt_session_key,
    new_session_key,
)
from ._ksef_export import KsefExport
from ._ksef_inbox import _intact
from ._ksef_inbox import parse_time as _parse_time
from ._tokens import AccessToken, TokenShelf
from .base import (
    STATUS_ACCEPTED,
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    TransportConfig,
    TransportStatus,
)
from .base import Transport as Transport
from .environment import Environment

__all__ = [
    "KSEF_API_URLS", "KsefTransport", "encrypt_ksef_token", "encrypt_session_key",
    "aes_encrypt", "aes_decrypt", "new_session_key", "ksef_certificate_verification_url",
    "ksef_invoice_status",
]

#: API base per environment, as the ``servers`` entry of each environment's
#: OpenAPI document states it (08/12/2026).
KSEF_API_URLS = {
    "test": "https://api-test.ksef.mf.gov.pl/v2",
    "demo": "https://api-demo.ksef.mf.gov.pl/v2",
    "prod": "https://api.ksef.mf.gov.pl/v2",
}

#: ``SessionInvoiceStatusResponse.status.code`` (OpenAPI 2.10.1).
_INVOICE_STATUS = {
    100: STATUS_PENDING,   # przyjęta do dalszego przetwarzania
    150: STATUS_PENDING,   # trwa przetwarzanie
    200: STATUS_ACCEPTED,  # sukces: numer KSeF nadany
    405: STATUS_REJECTED,  # anulowane z powodu błędu sesji
    410: STATUS_REJECTED,  # nieprawidłowy zakres uprawnień
    415: STATUS_REJECTED,  # faktura z załącznikiem niedozwolona
    430: STATUS_REJECTED,  # błąd weryfikacji pliku faktury
    435: STATUS_REJECTED,  # błąd odszyfrowania pliku
    440: STATUS_REJECTED,  # duplikat faktury
    450: STATUS_REJECTED,  # błąd weryfikacji semantyki dokumentu
    500: STATUS_ERROR,     # nieznany błąd
    550: STATUS_ERROR,     # anulowana przez system: ponowić
}


def ksef_invoice_status(code: int | None) -> str:
    """A KSeF invoice status code on the package's ``STATUS_*`` vocabulary."""
    return _INVOICE_STATUS.get(code or 0, STATUS_UNKNOWN)


def ksef_certificate_verification_url(xml: bytes, *, private_key: Any, certificate_serial: str,
                                      seller_nip: str, context_value: str,
                                      context_type: str = "Nip",
                                      environment: str = "prod") -> str:
    """KOD II: the link that proves who issued an *offline* invoice.

    ``{host}/certificate/{context type}/{context}/{seller NIP}/{serial}/{hash}/
    {signature}``, where the signature covers the same path without
    ``https://`` and is made with the private key of a KSeF certificate of
    type *Offline*: RSASSA-PSS (SHA-256, MGF1-SHA-256, 32-byte salt) or ECDSA
    P-256 in IEEE P1363 form (``r || s``), Base64URL («Kody weryfikujące QR»,
    21/08/2025). Under the code goes the word «CERTYFIKAT».

    ``private_key`` is a ``cryptography`` private key object.
    """
    host = KSEF_QR_HOSTS.get(environment)
    if host is None:
        raise ProviderConfigError(f"Ambiente KSeF sconosciuto: {environment!r}")
    if context_type not in ("Nip", "InternalId", "NipVatUe", "PeppolId"):
        raise ProviderConfigError(f"Tipo di contesto KSeF sconosciuto: {context_type!r}")
    path = (f"{host.removeprefix('https://')}/certificate/{context_type}/{context_value}/"
            f"{seller_nip}/{certificate_serial}/{ksef_invoice_hash(xml)}")
    c = _crypto()
    if isinstance(private_key, c["rsa"].RSAPrivateKey):
        signature = private_key.sign(path.encode(), c["asym"].PSS(
            mgf=c["asym"].MGF1(c["hashes"].SHA256()), salt_length=32), c["hashes"].SHA256())
    elif isinstance(private_key, c["ec"].EllipticCurvePrivateKey):
        der = private_key.sign(path.encode(), c["ec"].ECDSA(c["hashes"].SHA256()))
        r, s = c["dss"](der)
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    else:
        raise ProviderConfigError("KOD II: chiave privata RSA o EC P-256 richiesta")
    encoded = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return f"https://{path}/{encoded}"


# ── the transport (extra ``providers``) ────────────────────────────────────


def _until(value: str | None, *, margin: float = 0) -> float:
    """Il termine scritto da KSeF, sull'orologio dei token (:mod:`._tokens`).
    Senza un termine leggibile il token non si riusa."""
    end = _parse_time(value)
    left = (end - datetime.now(UTC)).total_seconds() if end else 0.0
    return time.monotonic() + max(left - margin, 0.0)


def _explained(response: Any) -> str:
    """Il corpo di un errore HTTP di KSeF, letto."""
    return _error_message(response.json())


def _error_message(body: Any) -> str:
    """The useful part of a KSeF error, in either of its two shapes; empty when
    it has neither."""
    if isinstance(body, dict):
        exc = body.get("exception")
        if isinstance(exc, dict):
            parts = [f"{d.get('exceptionCode')} {d.get('exceptionDescription') or ''}".strip()
                     + (f" ({'; '.join(d.get('details') or [])})" if d.get("details") else "")
                     for d in exc.get("exceptionDetailList") or []]
            if parts:
                return " | ".join(parts)
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            return " | ".join(
                f"{e.get('code')} {e.get('description') or ''}".strip()
                + (f" ({'; '.join(e.get('details') or [])})" if e.get("details") else "")
                for e in errors)
        status = body.get("status")
        if isinstance(status, dict):
            return f"{status.get('code')} {status.get('description') or ''}".strip()
        if body.get("detail"):
            return str(body["detail"])
    return ""


@dataclass(frozen=True)
class _Certificate:
    """Un certificato del Ministero, con ciò per cui vale."""

    der: bytes
    key_id: str | None
    usage: tuple[str, ...]
    start: datetime | None
    end: datetime | None


def _certificates(listed: Any) -> list[_Certificate]:
    """L'elenco di KSeF. Una voce che non si legge si salta."""
    found = []
    for item in listed if isinstance(listed, list) else []:
        with contextlib.suppress(*ODD_ANSWER):
            der = base64.b64decode(item["certificate"])
            _crypto()["x509"].load_der_x509_certificate(der)
            found.append(_Certificate(der, item.get("publicKeyId"), tuple(item["usage"]),
                                      _parse_time(item.get("validFrom")), _parse_time(item.get("validTo"))))
    return found


def _in_force(known: list[_Certificate], usage: str) -> _Certificate | None:
    now = datetime.now(UTC)
    usable = [c for c in known if usage in c.usage
              and not (c.start and c.start > now) and not (c.end and c.end < now)]
    return max(usable, key=lambda c: c.start or now, default=None)


class KsefTransport(KsefExport):
    """KSeF 2.0, interactive session, KSeF-token authentication.

    ``config.api_key`` is the KSeF token, ``config.company_id`` the NIP of the
    context (the seller). ``config.extra``:

    * ``environment`` — which of the Ministry's test environments the sandbox
      is: ``"test"`` (default) or ``"demo"``. ``"prod"`` is the real one: with
      ``environment="sandbox"`` on the config it is refused, so it never turns a
      test into a real sending. Without it, as in 0.12, this word decides, and
      the default is ``test`` when ``config.sandbox`` is true, ``prod`` otherwise.
    * ``offline_mode`` — declare the invoice issued offline (``offlineMode``).
    * ``poll_interval`` (seconds, default 1) and ``max_polls`` (default 30) for
      the authentication wait.
    * ``lookback_days`` (default 30) — how far back :meth:`list_received` looks
      without ``since``; ``subject_type`` (default ``Subject2``, the buyer) — the
      role in which the company appears on the invoices to list.
    * ``use_exports`` — :meth:`list_received` and :meth:`received` go through the
      packages of :meth:`export_received`, which bring the files along: for whoever
      receives more than 64 invoices an hour. ``export_wait`` (seconds, default 300)
      is how long to wait for a package, ``export_days`` (default 99, the most KSeF
      allows) how long a period it covers, ``export_max_bytes`` (default 1 GiB) how
      much of it may be opened in memory.
    * ``http_transport`` — an ``httpx`` transport, for tests
      (``httpx.MockTransport``).
    """

    name = "ksef"
    preset_transports = ("ksef",)
    default_preset = "ksef"
    production_urls = (KSEF_API_URLS["prod"],)
    sandbox_urls = (KSEF_API_URLS["test"], KSEF_API_URLS["demo"])
    simulator_defaults: ClassVar[dict[str, Any]] = {"api_key": "simulator", "company_id": "0000000000"}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config = self.config
        if not config.api_key:
            raise ProviderConfigError("KSeF: serve il token KSeF (api_key)")
        nip = "".join(ch for ch in (config.company_id or "") if ch.isdigit())
        if len(nip) != 10:
            raise ProviderConfigError(
                "KSeF: serve il NIP del contesto (company_id, 10 cifre): è il venditore "
                "per cui il token è stato generato")
        self.nip = nip
        #: The Ministry's own name of the environment: ``test``, ``demo``, ``prod``.
        self.ksef_environment = self._native_environment(config)
        given = (config.base_url or "").rstrip("/")
        test = KSEF_API_URLS[self.ksef_environment] if self.ksef_environment != "prod" else None
        if test and given in self.sandbox_urls:
            given = ""  # the preset's test host: ``environment`` says which of the two
        if self._gate.legacy:
            # The Ministry's own words, as 0.12 reported them. A host that is
            # none of the three official ones is used as given.
            self.environment = self.ksef_environment
            if not given or given in KSEF_API_URLS.values():
                given = KSEF_API_URLS[self.ksef_environment]
        self.base = str(self.route(given, live=KSEF_API_URLS["prod"], test=test)).rstrip("/")
        # Un token KSeF vale per il suo contesto: lo dividono i trasporti dello
        # stesso processo, come per ogni fornitore che limita gli accessi.
        self._shelf = TokenShelf(config.extra.get("http_transport") or self._gate.inner,
                                 self.base, nip, config.api_key)
        self._certificates: list[_Certificate] = []

    def _native_environment(self, config: TransportConfig) -> str:
        """``test``, ``demo`` or ``prod``, never against the environment asked."""
        asked = config.extra.get("environment")
        if asked and asked not in KSEF_API_URLS:
            raise ProviderConfigError(
                f"KSeF: ambiente {asked!r} sconosciuto ({', '.join(KSEF_API_URLS)})")
        given = (config.base_url or "").rstrip("/")
        if self._gate.legacy:
            named = {url: env for env, url in KSEF_API_URLS.items()}
            return str(asked or named.get(given) or ("test" if config.sandbox else "prod"))
        live = self._gate.environment is Environment.PRODUCTION
        if asked and (asked == "prod") != live:
            raise ProviderConfigError(
                f"KSeF: extra['environment']={asked!r} e environment="
                f"{self._gate.environment.value!r} si contraddicono. La produzione si chiede "
                "con environment='production'; extra['environment'] sceglie fra 'test' e 'demo'.")
        if live:
            return "prod"
        by_host = {url: env for env, url in KSEF_API_URLS.items() if env != "prod"}
        return str(asked or by_host.get(given) or "test")

    # ── HTTP ───────────────────────────────────────────────────────────

    def _client(self) -> Any:
        given = self.config.extra.get("http_transport")
        if given is None:
            return self.wire.http(timeout=self.config.timeout)
        return self._gate.guard(_import_httpx().AsyncClient(
            timeout=self.config.timeout, transport=given, follow_redirects=False))

    async def _request(self, client, method: str, path: str, *, bearer: str | None = None,
                       json: Any = None, accept: str = "application/json",
                       access: bool = False, document: bool = True, whole: bool = False) -> Any:
        """One call, under the package's rules for errors and repetitions.
        ``whole`` gives the response itself, headers included."""
        headers = {"Accept": accept}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        response = await request(method, f"{self.base}{path}", headers=headers, json=json,
                                 client=client, access=access, explain=_explained, document=document)
        if whole or accept != "application/json":
            return response if whole else response.content
        if not response.content:
            return {}
        try:
            return response.json()
        except (ValueError, RecursionError) as exc:
            message = f"KSeF: risposta non JSON da {path}"
            if method != "GET" and not access and document:
                raise OutcomeUnknown(f"{message}. La richiesta potrebbe essere stata presa: verificare "
                                     "la sessione prima di ritrasmettere.", raw={"path": path}) from exc
            raise ProviderError(message, raw={"path": path}) from exc

    @staticmethod
    def _field(answer: Any, path: str, *, sent: bool = False) -> Any:
        """Un campo che la risposta deve avere. ``sent``: la richiesta mandava
        qualcosa, quindi senza quel campo l'esito non si conosce."""
        value = read_path(answer, path)
        if identifier(value) is None:
            kind = OutcomeUnknown if sent else ProviderError
            raise kind(f"KSeF: la risposta non porta {path!r}",
                       raw=answer if isinstance(answer, dict) else {"body": str(answer)[:300]})
        return value

    # ── keys and authentication ────────────────────────────────────────

    async def _certificate(self, client, usage: str) -> tuple[bytes, str | None]:
        """The Ministry's certificate for ``usage``, the most recent in force.
        Asked for again when none of the known ones is: the Ministry rotates
        them, and a transport may live for months."""
        found = _in_force(self._certificates, usage)
        if found is None:
            listed = await self._request(client, "GET", "/security/public-key-certificates")
            self._certificates = _certificates(listed)
            found = _in_force(self._certificates, usage)
        if found is None:
            raise ProviderError(f"KSeF: nessun certificato del Ministero in vigore per {usage}")
        return found.der, found.key_id

    async def _encryption(self, client) -> tuple[bytes, bytes, dict[str, Any]]:
        """A fresh AES key with its IV, and the ``encryption`` field that hands them to
        the Ministry: for a session, or for a package of received invoices."""
        certificate, key_id = await self._certificate(client, "SymmetricKeyEncryption")
        key, iv = new_session_key()
        encryption: dict[str, Any] = {
            "encryptedSymmetricKey": encrypt_session_key(key, certificate),
            "initializationVector": base64.b64encode(iv).decode("ascii"),
        }
        if key_id:
            encryption["publicKeyId"] = key_id
        return key, iv, encryption

    async def _call(self, client, method: str, path: str, **options: Any) -> Any:
        """One call with the access token, renewed once on a ``401``: a ``401``
        means the call was not processed, so repeating it duplicates nothing."""
        token = await self._authenticate(client)
        try:
            return await self._request(client, method, path, bearer=token, **options)
        except CredentialsRejected as exc:
            if exc.raw.get("status_code") != 401:
                raise
        token = await self._authenticate(client, rejected=token)
        return await self._request(client, method, path, bearer=token, **options)

    async def _authenticate(self, client, *, rejected: str | None = None) -> str:
        """The access token, refreshed or asked for again. ``rejected`` is one
        KSeF has just refused."""
        async with self._shelf.lock():
            token = self._shelf.token
            if token and token.usable and token.value != rejected:
                return token.value
            renewed = await self._renewed(client, token) if token and token.refreshable else None
            self._shelf.token = renewed or await self._new_access(client)
            return self._shelf.token.value

    async def _renewed(self, client, token: AccessToken) -> AccessToken | None:
        """The access token from the refresh token, ``None`` if it no longer works."""
        try:
            data = await self._request(client, "POST", "/auth/token/refresh", bearer=token.refresh, access=True)
        except CredentialsRejected:
            # Revocato, o consumato altrove: si rifà l'accesso, invece di
            # ripetere lo stesso rifiuto finché il termine non passa.
            return None
        access = data.get("accessToken") or {}
        if not access.get("token"):
            return None
        return AccessToken(access["token"], _until(access.get("validUntil"), margin=60),
                           refresh=token.refresh, refresh_until=token.refresh_until)

    async def _new_access(self, client) -> AccessToken:
        """The whole KSeF-token authentication (steps 1-5 of the module)."""
        challenge = await self._request(client, "POST", "/auth/challenge", access=True)
        certificate, key_id = await self._certificate(client, "KsefTokenEncryption")
        body: dict[str, Any] = {
            "challenge": self._field(challenge, "challenge"),
            "contextIdentifier": {"type": "Nip", "value": self.nip},
            "encryptedToken": encrypt_ksef_token(self.config.api_key or "",
                                                 int(self._field(challenge, "timestampMs")), certificate),
        }
        if key_id:
            body["publicKeyId"] = key_id
        started = await self._request(client, "POST", "/auth/ksef-token", json=body, access=True)
        operation = self._field(started, "authenticationToken.token")
        await self._wait_for_access(client, self._field(started, "referenceNumber"), operation)
        tokens = await self._request(client, "POST", "/auth/token/redeem", bearer=operation, access=True)
        refresh = tokens.get("refreshToken") or {}
        return AccessToken(self._field(tokens, "accessToken.token"),
                           _until(read_path(tokens, "accessToken.validUntil"), margin=60),
                           refresh=refresh.get("token"),
                           refresh_until=_until(refresh.get("validUntil")))

    async def _wait_for_access(self, client, reference: str, operation: str) -> None:
        interval = float(self.config.extra.get("poll_interval", 1.0))
        for _ in range(int(self.config.extra.get("max_polls", 30))):
            state = await self._request(client, "GET", f"/auth/rev2/{quote(reference, safe='')}", bearer=operation)
            code = read_path(state, "status.code")
            if code == 200:
                return
            if code != 100:
                raise CredentialsRejected(
                    f"KSeF: autenticazione rifiutata: {_error_message(state) or str(state)[:300]} "
                    f"{'; '.join(read_path(state, 'status.details') or [])}".strip(),
                    status=STATUS_REJECTED, raw=state, code=code)
            await asyncio.sleep(interval)
        raise ProviderUnreachable("KSeF: l'autenticazione è ancora in corso: riprovare",
                                  status=STATUS_PENDING, raw={"referenceNumber": reference})

    async def check_access(self) -> bool:
        """L'autenticazione col token KSeF. Nessuna sessione di invio si apre."""
        async with self._client() as client:
            await self._authenticate(client)
        return True

    # ── sending ────────────────────────────────────────────────────────

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        if rendered.standard != "ksef":
            raise ProviderConfigError(
                f"KSeF accetta solo FA(3): renderizzare con get_renderer('ksef'), non "
                f"{rendered.standard!r}")
        invoice.validate()
        async with self._client() as client:
            key, iv, encryption = await self._encryption(client)
            session = await self._call(client, "POST", "/sessions/online", document=False,
                                       json={"formCode": dict(FA3_FORM_CODE), "encryption": encryption})
            session_ref = self._field(session, "referenceNumber")
            encrypted = aes_encrypt(rendered.content, key, iv)
            try:
                sent = await self._call(
                    client, "POST", f"/sessions/online/{quote(session_ref, safe='')}/invoices",
                    json={
                        "invoiceHash": _sha256_b64(rendered.content),
                        "invoiceSize": len(rendered.content),
                        "encryptedInvoiceHash": _sha256_b64(encrypted),
                        "encryptedInvoiceSize": len(encrypted),
                        "encryptedInvoiceContent": base64.b64encode(encrypted).decode("ascii"),
                        "offlineMode": bool(self.config.extra.get("offline_mode", False)),
                    })
                invoice_ref = self._field(sent, "referenceNumber", sent=True)
            except OutcomeUnknown as exc:
                # La sessione dice se la fattura c'è: senza il suo riferimento
                # non si potrebbe più chiedere.
                exc.raw["session"] = session_ref
                raise
            closing = await self._close(client, session_ref)
        return SubmissionResult(
            transport=self.name, status=STATUS_SUBMITTED,
            provider_id=f"{session_ref}/{invoice_ref}", filename=rendered.filename,
            message="Fattura inviata a KSeF: il numero KSeF arriva con lo stato" + (
                f". La sessione non si è chiusa ({closing}): l'UPO della sessione arriverà più tardi, "
                "la fattura non va ritrasmessa" if closing else ""),
            raw={"session": session, "invoice": sent, "environment": self.ksef_environment,
                 **({"close_error": closing} if closing else {})})

    async def _close(self, client, session_ref: str) -> str | None:
        """Close the session. Closing does not stop the processing: it starts
        the session UPO. The invoice is already with KSeF, so a failure here is
        reported and never raised: raising lost its reference."""
        if not self.config.extra.get("close_session", True):
            return None
        try:
            await self._call(client, "POST", f"/sessions/online/{quote(session_ref, safe='')}/close",
                             document=False)
        except ProviderError as exc:
            return str(exc)
        return None

    # ── un invio dall'esito sconosciuto ────────────────────────────────

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Cerca la fattura nella sua sessione, per impronta (``invoiceHash``).

        ``raw["session"]`` arriva dall'errore. Senza sessione, o se lì la
        fattura non c'è, si può rimandare: KSeF rifiuta un duplicato (stato
        440) e dice il numero di quella che ha già.
        """
        session = (raw or {}).get("session")
        # In un risultato è la risposta intera, in un errore il suo riferimento.
        session_ref = str((session.get("referenceNumber") if isinstance(session, dict) else session) or "")
        if not session_ref:
            return Recovery.unknown(
                "KSeF: la sessione dell'invio non si conosce. Si può ritrasmettere la stessa fattura: se era "
                "arrivata, lo stato è 440 (duplicato) col numero KSeF di quella valida.", safe_to_resend=True)
        wanted = _sha256_b64(rendered.content)
        async with self._client() as client:
            listed = await self._call(client, "GET", f"/sessions/{quote(session_ref, safe='')}/invoices")
        for item in require_list("KSeF", listed if isinstance(listed, dict) else {}, "invoices", "invoiceHash"):
            if item.get("invoiceHash") == wanted:
                return Recovery.received(SubmissionResult(
                    transport=self.name, status=STATUS_SUBMITTED, filename=rendered.filename,
                    provider_id=f"{session_ref}/{self._field(item, 'referenceNumber')}",
                    sdi_id=item.get("ksefNumber"), message="Trovata nella sessione KSeF dell'invio", raw=item))
        return Recovery.not_received("KSeF: la fattura non è nella sessione dell'invio. Si può ritrasmettere.")

    @staticmethod
    def _split(provider_id: str) -> tuple[str, str]:
        session_ref, _, invoice_ref = (provider_id or "").partition("/")
        if not session_ref or not invoice_ref:
            raise ProviderConfigError(
                f"KSeF: provider_id '{provider_id}' non valido (atteso 'sessione/fattura')")
        return session_ref, invoice_ref

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        session_ref, invoice_ref = self._split(provider_id)
        async with self._client() as client:
            data = await self._call(client, "GET", f"/sessions/{quote(session_ref, safe='')}/invoices/"
                                    f"{quote(invoice_ref, safe='')}")
        status = data.get("status") or {}
        code = status.get("code")
        details = "; ".join(status.get("details") or [])
        message = f"{status.get('description') or ''}{f': {details}' if details else ''}"
        original = read_path(status, "extensions.originalKsefNumber")
        if original:
            message += f". Numero KSeF della fattura già accettata: {original}"
        return TransportStatus(
            transport=self.name, provider_id=provider_id,
            status=ksef_invoice_status(code), sdi_id=data.get("ksefNumber"),
            sdi_status=str(code) if code is not None else None, message=message or None, raw=data)

    async def fetch_upo(self, provider_id: str) -> bytes:
        """The invoice's UPO, the official receipt (schema ``upo-v4-3.xsd``)."""
        session_ref, invoice_ref = self._split(provider_id)
        async with self._client() as client:
            return _intact(await self._call(
                client, "GET", f"/sessions/{quote(session_ref, safe='')}/invoices/"
                f"{quote(invoice_ref, safe='')}/upo", accept="application/xml", whole=True))
