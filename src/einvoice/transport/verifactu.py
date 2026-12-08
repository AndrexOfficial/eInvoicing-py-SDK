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
from typing import Any

from ..errors import ProviderConfigError, ProviderError
from ..formats.base import RenderedDocument
from ..models import Invoice
from ..verifactu.submission import (
    ENDPOINTS,
    SubmissionResponse,
    parse_response,
    soap_envelope,
)
from .base import (
    STATUS_ACCEPTED,
    STATUS_REJECTED,
    STATUS_UNKNOWN,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)

__all__ = ["VerifactuTransport", "client_ssl_context"]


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

    def __init__(self, config: TransportConfig, *,
                 client_factory: Callable[[], Any] | None = None):
        super().__init__(config)
        self._client_factory = client_factory

    @property
    def endpoint(self) -> str:
        if self.config.base_url:
            return self.config.base_url
        seal = bool(self.config.extra.get("seal"))
        env = "test" if self.config.sandbox else "production"
        return ENDPOINTS[f"{env}_seal" if seal else env]

    def _client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory()
        from ._http import _import_httpx

        httpx = _import_httpx()
        extra = self.config.extra
        ctx = client_ssl_context(
            p12=extra.get("p12"), p12_path=extra.get("p12_path"),
            passphrase=self.config.password, cert_file=extra.get("cert_file"),
            key_file=extra.get("key_file"))
        return httpx.AsyncClient(verify=ctx, timeout=self.config.timeout)

    async def send(self, submission: bytes) -> SubmissionResponse:
        """POST one ``RegFactuSistemaFacturacion`` message and read the answer.

        :raises VerifactuFault: the AEAT refused the whole message (SOAP
            Fault); ``retryable`` says whether to just send it again.
        :raises ProviderError: the network failed or the answer is not SOAP —
            the message may or may not have arrived: re-send the *same*
            records (the AEAT answers a duplicate with its stored state).
        """
        body = soap_envelope(submission)
        headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'}
        client = self._client()
        try:
            async with client:
                response = await client.post(self.endpoint, content=body, headers=headers)
        except Exception as exc:
            raise ProviderError(f"VERI*FACTU: errore di rete verso {self.endpoint}: {exc}",
                                status="error", raw={"retryable": True}) from exc
        text = response.content
        if response.status_code >= 400 and b"Fault" not in text:
            raise ProviderError(
                f"VERI*FACTU: HTTP {response.status_code} da {self.endpoint}",
                status="error",
                raw={"status_code": response.status_code, "body": text[:1000].decode("utf-8", "replace"),
                     "retryable": response.status_code >= 500})
        return parse_response(text)

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Send a message rendered by :class:`~einvoice.verifactu.VerifactuRenderer`.

        The status is the record's: ``accepted`` for Correcto and
        AceptadoConErrores (the message says which, and ``raw`` carries the
        whole answer), ``rejected`` for Incorrecto.
        """
        if rendered.standard != "verifactu":
            raise ProviderConfigError(
                f"VERI*FACTU trasmette registri di fatturazione, non un documento "
                f"'{rendered.standard}': renderizzare con VerifactuRenderer")
        answer = await self.send(rendered.content)
        line = answer.records[0] if answer.records else None
        status = STATUS_ACCEPTED if line is not None and line.accepted else STATUS_REJECTED
        message = None
        if line is not None and line.error_code is not None:
            message = f"{line.status} [{line.error_code}] {line.error_description or ''}".strip()
        return SubmissionResult(
            transport=self.name, status=status, provider_id=answer.csv,
            filename=rendered.filename, message=message or answer.status,
            raw={"status": answer.status, "wait_seconds": answer.wait_seconds,
                 "csv": answer.csv,
                 "records": [{"number": r.invoice.number if r.invoice else None,
                              "status": r.status, "error_code": r.error_code,
                              "error_description": r.error_description}
                             for r in answer.records]},
        )

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """VERI*FACTU answers synchronously: the outcome is in the answer to
        :meth:`send`. The AEAT's query service (ConsultaFactuSistemaFacturacion)
        is not implemented here."""
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN,
            message="VERI*FACTU risponde in modo sincrono: l'esito è nella risposta all'invio")
