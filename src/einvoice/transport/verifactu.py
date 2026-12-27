"""Send VERI*FACTU records to the AEAT: SOAP 1.1 over TLS with a client certificate.

The AEAT identifies the sender by the qualified certificate of the TLS
connection — the taxpayer's, a representative's («apoderado») or a «colaborador
social»'s; a seal certificate goes to the ``…10`` hosts. There is no API key
and no login: the certificate *is* the credential. Endpoints are the
VERI*FACTU ports of ``SistemaFacturacion.wsdl`` (tikeV1.0, read on
2026-12-08), test (``prewww1.aeat.es``) and production.

    from einvoice.transport.verifactu import VerifactuTransport
    from einvoice.transport import TransportConfig

    t = VerifactuTransport(TransportConfig(
        name="verifactu", sandbox=True, password="…",
        extra={"p12_path": "/secrets/certificado.p12"}))
    answer = await t.send(build_submission(records, taxpayer_name=..., taxpayer_nif=...))
    flow.sent(now, answer)                 # wait answer.wait_seconds before the next

``extra`` keys: ``p12`` (bytes) or ``p12_path``, or ``cert_file`` + ``key_file``
(PEM); ``seal=True`` for a seal certificate. ``base_url`` overrides the
endpoint.

The server certificate of the AEAT hosts chains to «AC RAIZ FNMT-RCM SERVIDORES
SEGUROS», which is in Mozilla's store (``certifi``, which ``httpx`` brings) but
missing from some system stores: the TLS context here trusts ``certifi``.
"""
from __future__ import annotations

import os
import secrets
import ssl
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

from ..errors import CredentialsRejected, OutcomeUnknown, ProviderConfigError, ProviderError, ValidationError
from ..formats.base import RenderedDocument
from ..models import Invoice
from ..verifactu.submission import (
    ENDPOINTS,
    RecordOutcome,
    SubmissionResponse,
    VerifactuFault,
    parse_response,
    soap_envelope,
)
from ._http import request
from .base import (
    STATUS_ACCEPTED,
    STATUS_REJECTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)

__all__ = ["VerifactuTransport", "CertificateRefused", "client_ssl_context"]

#: «Registro de facturación duplicado»: l'AEAT ha già questo registro.
_DUPLICATE = 3000
#: Come l'AEAT dice che il registro che ha già era valido (``EstadoRegistroSFType``).
_HELD_VALID = frozenset({"Correcta", "AceptadaConErrores"})
#: I ``Fault`` che parlano di chi presenta (``errores.properties``): 4112 «El
#: titular del certificado debe ser Obligado Emisión, Colaborador Social,
#: Apoderado o Sucesor», 4141 «su acceso al sistema VERIFACTU ha sido suspendido».
_CERTIFICATE_FAULTS = frozenset({4112, 4141})


class CertificateRefused(VerifactuFault, CredentialsRejected):
    """L'AEAT non accetta chi presenta: il certificato non può farlo per questo
    contribuente, o il suo accesso è sospeso."""


def _held(line: RecordOutcome | None) -> bool:
    """La riga dice che il registro è già all'AEAT, valido: è quello di prima."""
    return line is not None and line.error_code == _DUPLICATE and line.duplicate_status in _HELD_VALID


def client_ssl_context(*, p12: bytes | None = None, p12_path: str | None = None,
                       passphrase: str | bytes | None = None, cert_file: str | None = None,
                       key_file: str | None = None) -> ssl.SSLContext:
    """A TLS context that presents the client certificate and trusts ``certifi``.

    A PKCS#12 archive is opened with ``cryptography`` and handed to OpenSSL
    through two files in a private temporary directory, deleted as soon as
    OpenSSL has read them (``load_cert_chain`` only reads paths). The private
    key in there is encrypted with a random one-time password.

    :raises ProviderConfigError: no certificate, or one that does not open.
    """
    try:
        import certifi
        cafile: str | None = certifi.where()
    except ImportError:  # pragma: no cover - certifi comes with httpx
        cafile = None
    ctx = ssl.create_default_context(cafile=cafile)
    if cert_file and key_file:
        ctx.load_cert_chain(cert_file, key_file,
                            password=passphrase.decode() if isinstance(passphrase, bytes) else passphrase)
        return ctx
    if p12 is None and p12_path:
        p12 = Path(p12_path).read_bytes()
    if p12 is None:
        raise ProviderConfigError(
            "VERI*FACTU: serve il certificato (extra['p12'] o extra['p12_path'], oppure "
            "extra['cert_file'] + extra['key_file'])")
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.serialization import pkcs12
    except ImportError as exc:  # pragma: no cover
        raise ProviderConfigError(
            "VERI*FACTU: aprire un PKCS#12 richiede 'cryptography': pip install einvoice[verifactu]"
        ) from exc
    pw = passphrase.encode("utf-8") if isinstance(passphrase, str) else passphrase
    try:
        key, cert, chain = pkcs12.load_key_and_certificates(p12, pw or None)
    except Exception as exc:
        raise ProviderConfigError(f"VERI*FACTU: PKCS#12 non valido o passphrase errata: {exc}") from exc
    if key is None or cert is None:
        raise ProviderConfigError("VERI*FACTU: il PKCS#12 non contiene chiave e certificato")
    # The key touches the disk only encrypted, with a one-time password that
    # never leaves this function: a copy of the temporary folder (a crash
    # dump, a backup agent, a container snapshot) holds nothing usable.
    one_time = secrets.token_bytes(32)
    with tempfile.TemporaryDirectory(prefix="verifactu-") as folder:
        key_path = os.path.join(folder, "key.pem")
        cert_path = os.path.join(folder, "cert.pem")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(key_path, flags, 0o600), "wb") as fh:
            fh.write(key.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.PKCS8,
                                       serialization.BestAvailableEncryption(one_time)))
        with os.fdopen(os.open(cert_path, flags, 0o600), "wb") as fh:
            fh.write(cert.public_bytes(serialization.Encoding.PEM))
            for extra in chain or []:
                fh.write(extra.public_bytes(serialization.Encoding.PEM))
        ctx.load_cert_chain(cert_path, key_path, password=one_time)
    return ctx


class VerifactuTransport(Transport):
    """The AEAT VERI*FACTU web service (``RegFactuSistemaFacturacion``).

    ``client_factory`` exists for tests and for hosts with their own HTTP
    stack: a callable returning an ``httpx.AsyncClient``-like object.
    """

    name = "verifactu"
    preset_transports = ("verifactu",)
    default_preset = "verifactu"
    production_urls = (ENDPOINTS["production"], ENDPOINTS["production_seal"])
    sandbox_urls = (ENDPOINTS["test"], ENDPOINTS["test_seal"])
    simulator_defaults: ClassVar[dict[str, Any]] = {"password": "simulator"}

    def __init__(self, config: TransportConfig, *,
                 client_factory: Callable[[], Any] | None = None):
        super().__init__(config)
        self._client_factory = client_factory

        _ = self.endpoint  # un indirizzo che non va si dice qui, non al primo invio

    @property
    def endpoint(self) -> str:
        given = (self.config.base_url or "").rstrip("/")
        seal = "_seal" if self.config.extra.get("seal") else ""
        live, test = ENDPOINTS["production" + seal], ENDPOINTS["test" + seal]
        # Il preset passa l'host del certificato personale: con un sello vale
        # l'altro dello stesso ambiente.
        same_side = {ENDPOINTS["production"]: live, ENDPOINTS["test"]: test}
        return str(self.route(same_side.get(given, given), live=live, test=test))

    def _client(self) -> Any:
        if self._client_factory is not None:
            return self._gate.guard(self._client_factory())
        wire = self.wire
        return wire.http(timeout=self.config.timeout,
                         verify=True if wire.simulated else self._tls())

    def _tls(self) -> ssl.SSLContext:
        extra = self.config.extra
        return client_ssl_context(
            p12=extra.get("p12"), p12_path=extra.get("p12_path"),
            passphrase=self.config.password, cert_file=extra.get("cert_file"),
            key_file=extra.get("key_file"))

    async def send(self, submission: bytes) -> SubmissionResponse:
        """POST one ``RegFactuSistemaFacturacion`` message and read the answer.

        :raises VerifactuFault: the AEAT refused the whole message (SOAP
            Fault); ``retryable`` says whether to just send it again. When it
            is the certificate, it is also a
            :class:`~einvoice.errors.CredentialsRejected`.
        :raises ProviderUnreachable: niente è partito.
        :raises OutcomeUnknown: the message may or may not have arrived:
            re-send the *same* records (the AEAT answers a duplicate with its
            stored state, and :meth:`transmit` reads it as accepted).
        """
        headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'}
        client = self._client()
        try:
            async with client:
                response = await request("POST", self.endpoint, headers=headers, client=client,
                                         content=soap_envelope(submission), keep=_soap_fault)
        except ProviderError as exc:
            # Anche con l'esito sconosciuto gli stessi registri si rimandano.
            exc.raw["retryable"] = (exc.retryable or isinstance(exc, OutcomeUnknown)
                                    or exc.raw.get("status_code", 0) >= 500)
            if "status_code" not in exc.raw:
                exc.args = (f"VERI*FACTU: errore di rete verso {self.endpoint}. {exc}",)
            raise
        try:
            return parse_response(response.content)
        except VerifactuFault as fault:
            if fault.code in _CERTIFICATE_FAULTS:
                raise CertificateRefused(str(fault), code=fault.code, retryable=False, raw=fault.raw) from None
            raise
        except ValidationError as exc:
            # «Dati non validi» vorrebbe dire che niente è partito: qui il
            # messaggio è arrivato e la risposta non si legge.
            raise OutcomeUnknown(
                f"VERI*FACTU: risposta HTTP {response.status_code} non leggibile da {self.endpoint}. Il "
                "messaggio potrebbe essere stato registrato: rimandare gli stessi registri.",
                raw={"status_code": response.status_code, "retryable": True,
                     "body": response.content[:1000].decode("utf-8", "replace")}) from exc

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Send a message rendered by :class:`~einvoice.verifactu.VerifactuRenderer`.

        The status is the record's: ``accepted`` for Correcto and
        AceptadoConErrores (the message says which, and ``raw`` carries the
        whole answer), ``rejected`` for Incorrecto. Un registro che l'AEAT ha
        già, valido (codice 3000), è ``accepted``: è quello mandato prima.
        """
        if rendered.standard != "verifactu":
            raise ProviderConfigError(
                f"VERI*FACTU trasmette registri di fatturazione, non un documento "
                f"'{rendered.standard}': renderizzare con VerifactuRenderer")
        answer = await self.send(rendered.content)
        line = answer.records[0] if answer.records else None
        held = _held(line)
        status = STATUS_ACCEPTED if held or (line is not None and line.accepted) else STATUS_REJECTED
        message = None
        if line is not None and line.error_code is not None:
            message = f"{line.status} [{line.error_code}] {line.error_description or ''}".strip()
        if held:
            message = f"Registro già presente all'AEAT, {line.duplicate_status if line else ''} [{_DUPLICATE}]"
        return SubmissionResult(
            transport=self.name, status=status, provider_id=answer.csv,
            filename=rendered.filename, message=message or answer.status,
            raw={"status": answer.status, "wait_seconds": answer.wait_seconds,
                 "csv": answer.csv,
                 "records": [{"number": r.invoice.number if r.invoice else None,
                              "status": r.status, "error_code": r.error_code,
                              "error_description": r.error_description,
                              "duplicate_status": r.duplicate_status,
                              "duplicate_request_id": r.duplicate_request_id}
                             for r in answer.records]},
        )

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """L'AEAT riconosce un registro che ha già: si rimanda lo stesso."""
        return Recovery.unknown(
            "VERI*FACTU: rimandare gli stessi registri. L'AEAT risponde a un registro che ha già con lo "
            f"stato registrato (codice {_DUPLICATE}) e non ne crea un secondo.", safe_to_resend=True)

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """VERI*FACTU answers synchronously: the outcome is in the answer to
        :meth:`send`. The AEAT's query service (ConsultaFactuSistemaFacturacion)
        is not implemented here."""
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN,
            message="VERI*FACTU risponde in modo sincrono: l'esito è nella risposta all'invio")


def _soap_fault(response: Any) -> bool:
    """Un ``Fault`` arriva con HTTP 500, ed è una risposta da leggere."""
    return b"Fault" in response.content
