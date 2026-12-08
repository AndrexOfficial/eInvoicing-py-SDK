"""KSeF 2.0 transport — sending an FA(3) invoice to the Polish system.

The flow, every step from the Ministry of Finance's API (OpenAPI 2.10.1 on
production and demo, 2.11.0 on test, read on 08/12/2026 at
``https://api{,-demo,-test}.ksef.mf.gov.pl/docs/v2/openapi.json``) and its
integrator guide https://github.com/CIRFMF/ksef-docs («KSeF 2.0 – Przewodnik
dla Integratorów», 05/05/2026):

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

Only the KSeF-token authentication is implemented. The XAdES alternative —
an ``AuthTokenRequest`` signed with a qualified certificate, the trusted
profile or a KSeF certificate — needs XML canonicalisation and an XAdES
signer, which the package does not ship; the first token is generated once in
the Ministry's taxpayer application (see the setup guide of the ``ksef``
preset) and lasts until revoked.

``httpx`` (extra ``providers``) and ``cryptography`` (extra ``signing``) are
imported inside the functions that use them: the core stays dependency-free.

    from einvoice.transport import TransportConfig, get_transport

    t = get_transport("ksef", TransportConfig(
        name="ksef", api_key=token, company_id="5260001246",
        extra={"environment": "test"}))
    result = await t.transmit(rendered, invoice)     # provider_id = session/invoice
    status = await t.fetch_status(result.provider_id)  # status.sdi_id = KSeF number
    upo = await t.fetch_upo(result.provider_id)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from ..errors import EInvoiceError, ProviderConfigError, ProviderError, SigningUnavailable
from ..formats.base import RenderedDocument
from ..formats.ksef import FA3_FORM_CODE, KSEF_QR_HOSTS, ksef_invoice_hash
from ..models import Invoice
from ._http import IDEMPOTENT_METHODS, _outcome_unknown
from .base import (
    STATUS_ACCEPTED,
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)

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


# ── cryptography (extra ``signing``) ───────────────────────────────────────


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


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _error_message(body: Any) -> str:
    """The useful part of a KSeF error, in either of its two shapes."""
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
    return str(body)[:300]


class KsefTransport(Transport):
    """KSeF 2.0, interactive session, KSeF-token authentication.

    ``config.api_key`` is the KSeF token, ``config.company_id`` the NIP of the
    context (the seller). ``config.extra``:

    * ``environment`` — ``"test"``, ``"demo"`` or ``"prod"``; default ``test``
      when ``config.sandbox`` is true, ``prod`` otherwise. ``base_url``
      overrides the API host entirely.
    * ``offline_mode`` — declare the invoice issued offline (``offlineMode``).
    * ``poll_interval`` (seconds, default 1) and ``max_polls`` (default 30) for
      the authentication wait.
    * ``http_transport`` — an ``httpx`` transport, for tests
      (``httpx.MockTransport``).
    """

    name = "ksef"

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        if not config.api_key:
            raise ProviderConfigError("KSeF: serve il token KSeF (api_key)")
        nip = "".join(ch for ch in (config.company_id or "") if ch.isdigit())
        if len(nip) != 10:
            raise ProviderConfigError(
                "KSeF: serve il NIP del contesto (company_id, 10 cifre): è il venditore "
                "per cui il token è stato generato")
        self.nip = nip
        # The preset hands over its known host as ``base_url``; an explicit
        # ``environment`` still wins over it, and a host that is none of the
        # three official ones is used as given.
        given = (config.base_url or "").rstrip("/")
        known = {url: env for env, url in KSEF_API_URLS.items()}
        environment = config.extra.get("environment") or known.get(given) or (
            "test" if config.sandbox else "prod")
        if environment not in KSEF_API_URLS:
            raise ProviderConfigError(
                f"KSeF: ambiente {environment!r} sconosciuto ({', '.join(KSEF_API_URLS)})")
        self.environment = environment
        self.base = given if given and given not in known else KSEF_API_URLS[environment]
        self._access_token: str | None = None
        self._access_until: datetime | None = None
        self._refresh_token: str | None = None
        self._refresh_until: datetime | None = None
        self._certificates: list[dict] | None = None

    # ── HTTP ───────────────────────────────────────────────────────────

    def _client(self):
        try:
            import httpx
        except ModuleNotFoundError as exc:  # pragma: no cover
            raise EInvoiceError(
                "httpx non installato — `pip install einvoice[providers]` per KSeF") from exc
        transport = self.config.extra.get("http_transport")
        return httpx.AsyncClient(timeout=self.config.timeout, transport=transport)

    async def _request(self, client, method: str, path: str, *, bearer: str | None = None,
                       json: Any = None, accept: str = "application/json") -> Any:
        import httpx

        headers = {"Accept": accept}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        url = path if path.startswith("https://") else f"{self.base}{path}"
        try:
            response = await client.request(method, url, headers=headers, json=json)
        except httpx.HTTPError as exc:
            if method.upper() not in IDEMPOTENT_METHODS and _outcome_unknown(httpx, exc):
                # The request left: KSeF may have the invoice. Reported as
                # unknown, like every other write in the package, so the caller
                # looks at the session before sending it again.
                raise ProviderError(
                    f"KSeF: esito sconosciuto della chiamata {method} {path} "
                    f"({type(exc).__name__}). La richiesta potrebbe essere arrivata: "
                    "verificare lo stato della sessione prima di ritrasmettere.",
                    status="unknown", raw={"path": path, "outcome": "unknown"}) from exc
            raise ProviderError(f"KSeF: errore di rete verso {url}: {exc}") from exc
        if response.status_code >= 400:
            try:
                body: Any = response.json()
            except ValueError:
                body = response.text
            retry = response.headers.get("Retry-After")
            message = f"KSeF: HTTP {response.status_code} da {path}: {_error_message(body)}"
            if response.status_code == 429 and retry:
                message += f" (riprovare fra {retry} s)"
            raise ProviderError(message, status="error",
                                raw={"status_code": response.status_code, "body": body,
                                     "retry_after": retry})
        if accept != "application/json":
            return response.content
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError(f"KSeF: risposta non JSON da {path}") from exc

    # ── keys and authentication ────────────────────────────────────────

    async def _certificate(self, client, usage: str) -> tuple[bytes, str | None]:
        """The Ministry's certificate for ``usage``, the most recent in force."""
        if self._certificates is None:
            listed = await self._request(client, "GET", "/security/public-key-certificates")
            self._certificates = listed if isinstance(listed, list) else []
        now = datetime.now(UTC)
        usable = []
        for item in self._certificates:
            if usage not in (item.get("usage") or []):
                continue
            start, end = _parse_time(item.get("validFrom")), _parse_time(item.get("validTo"))
            if (start and start > now) or (end and end < now):
                continue
            usable.append((start or now, item))
        if not usable:
            raise ProviderError(f"KSeF: nessun certificato del Ministero in vigore per {usage}")
        chosen = max(usable, key=lambda pair: pair[0])[1]
        return base64.b64decode(chosen["certificate"]), chosen.get("publicKeyId")

    async def _authenticate(self, client) -> str:
        now = datetime.now(UTC)
        if self._access_token and self._access_until and self._access_until - now > timedelta(seconds=60):
            return self._access_token
        if self._refresh_token and self._refresh_until and self._refresh_until > now:
            data = await self._request(client, "POST", "/auth/token/refresh",
                                       bearer=self._refresh_token)
            token = (data.get("accessToken") or {})
            if token.get("token"):
                self._access_token = token["token"]
                self._access_until = _parse_time(token.get("validUntil"))
                return self._access_token
        challenge = await self._request(client, "POST", "/auth/challenge")
        certificate, key_id = await self._certificate(client, "KsefTokenEncryption")
        body: dict[str, Any] = {
            "challenge": challenge["challenge"],
            "contextIdentifier": {"type": "Nip", "value": self.nip},
            "encryptedToken": encrypt_ksef_token(self.config.api_key or "",
                                                 int(challenge["timestampMs"]), certificate),
        }
        if key_id:
            body["publicKeyId"] = key_id
        started = await self._request(client, "POST", "/auth/ksef-token", json=body)
        reference = started["referenceNumber"]
        operation = started["authenticationToken"]["token"]
        interval = float(self.config.extra.get("poll_interval", 1.0))
        for _ in range(int(self.config.extra.get("max_polls", 30))):
            state = await self._request(client, "GET", f"/auth/rev2/{reference}", bearer=operation)
            code = (state.get("status") or {}).get("code")
            if code == 200:
                break
            if code != 100:
                raise ProviderError(
                    f"KSeF: autenticazione rifiutata: {_error_message(state)} "
                    f"{'; '.join((state.get('status') or {}).get('details') or [])}".strip(),
                    status=STATUS_REJECTED, raw=state)
            await asyncio.sleep(interval)
        else:
            raise ProviderError("KSeF: l'autenticazione è ancora in corso: riprovare",
                                status=STATUS_PENDING, raw={"referenceNumber": reference})
        tokens = await self._request(client, "POST", "/auth/token/redeem", bearer=operation)
        self._access_token = tokens["accessToken"]["token"]
        self._access_until = _parse_time(tokens["accessToken"].get("validUntil"))
        refresh = tokens.get("refreshToken") or {}
        self._refresh_token = refresh.get("token")
        self._refresh_until = _parse_time(refresh.get("validUntil"))
        return self._access_token

    # ── sending ────────────────────────────────────────────────────────

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        if rendered.standard != "ksef":
            raise ProviderConfigError(
                f"KSeF accetta solo FA(3): renderizzare con get_renderer('ksef'), non "
                f"{rendered.standard!r}")
        invoice.validate()
        async with self._client() as client:
            access = await self._authenticate(client)
            certificate, key_id = await self._certificate(client, "SymmetricKeyEncryption")
            key, iv = new_session_key()
            encryption: dict[str, Any] = {
                "encryptedSymmetricKey": encrypt_session_key(key, certificate),
                "initializationVector": base64.b64encode(iv).decode("ascii"),
            }
            if key_id:
                encryption["publicKeyId"] = key_id
            session = await self._request(client, "POST", "/sessions/online", bearer=access,
                                          json={"formCode": dict(FA3_FORM_CODE),
                                                "encryption": encryption})
            session_ref = session["referenceNumber"]
            encrypted = aes_encrypt(rendered.content, key, iv)
            sent = await self._request(
                client, "POST", f"/sessions/online/{session_ref}/invoices", bearer=access,
                json={
                    "invoiceHash": _sha256_b64(rendered.content),
                    "invoiceSize": len(rendered.content),
                    "encryptedInvoiceHash": _sha256_b64(encrypted),
                    "encryptedInvoiceSize": len(encrypted),
                    "encryptedInvoiceContent": base64.b64encode(encrypted).decode("ascii"),
                    "offlineMode": bool(self.config.extra.get("offline_mode", False)),
                })
            invoice_ref = sent["referenceNumber"]
            if self.config.extra.get("close_session", True):
                # Closing does not stop the processing: it starts the session
                # UPO. The invoice's own status and UPO stay readable.
                await self._request(client, "POST", f"/sessions/online/{session_ref}/close",
                                    bearer=access)
        return SubmissionResult(
            transport=self.name, status=STATUS_SUBMITTED,
            provider_id=f"{session_ref}/{invoice_ref}", filename=rendered.filename,
            message="Fattura inviata a KSeF: il numero KSeF arriva con lo stato",
            raw={"session": session, "invoice": sent, "environment": self.environment})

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
            access = await self._authenticate(client)
            data = await self._request(client, "GET",
                                       f"/sessions/{session_ref}/invoices/{invoice_ref}",
                                       bearer=access)
        status = data.get("status") or {}
        code = status.get("code")
        details = "; ".join(status.get("details") or [])
        return TransportStatus(
            transport=self.name, provider_id=provider_id,
            status=ksef_invoice_status(code), sdi_id=data.get("ksefNumber"),
            sdi_status=str(code) if code is not None else None,
            message=f"{status.get('description') or ''}{f': {details}' if details else ''}" or None,
            raw=data)

    async def fetch_upo(self, provider_id: str) -> bytes:
        """The invoice's UPO, the official receipt (schema ``upo-v4-3.xsd``)."""
        session_ref, invoice_ref = self._split(provider_id)
        async with self._client() as client:
            access = await self._authenticate(client)
            content = await self._request(
                client, "GET", f"/sessions/{session_ref}/invoices/{invoice_ref}/upo",
                bearer=access, accept="application/xml")
        if not isinstance(content, bytes):  # pragma: no cover — _request returns bytes here
            raise ProviderError("KSeF: UPO non ricevuto")
        return content
