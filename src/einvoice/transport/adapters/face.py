"""FACe per gli integratori: la fattura all'ente pubblico spagnolo, senza passare dal portale.

Il servizio è ``facturasspp2``, la versione RPC-Literal del manuale «SOAP Retrocompatible
facturasspp», letto il 2026-12-26
(https://administracionelectronica.gob.es/ctt/resources/Soluciones/334/Descargas/Manual%20SOAP%20Retrocompatible%20facturasspp.pdf?idIniciativa=334&idElemento=27016).

* **La credenziale è un certificato**: ogni chiamata è firmata (WS-Security) con quello iscritto al
  portale degli integratori. Il PKCS#12 sta in ``extra["p12"]`` o ``extra["p12_path"]``, la sua
  password in ``password``.
* **La fattura parte firmata.** Un file che porta già una firma viaggia com'è: Facturae, oppure UBL e
  CII, che FACe prende ma questo pacchetto non scrive secondo le sue regole. Una Facturae non firmata
  si firma qui con lo stesso certificato, solo se chi chiama dice a che titolo:
  ``extra["signer_role"]`` è ``"emisor"`` per le proprie fatture, ``"tercero"`` per quelle di altri.
  Il file firmato torna in ``result.transmitted``, ed è l'originale da conservare.
* **L'email** riceve i cambi di stato. Vale ``extra["email"]``, o quella del venditore nella fattura.
* **Un errore** arriva in una risposta regolare, con un codice diverso da zero. Le risposte di FACe
  sono firmate, e quella firma qui non si controlla: a dire che risponde lei è il TLS.

FACe non ha una ricerca: dopo un esito sconosciuto la stessa fattura si rimanda, e se la prima era
arrivata la seconda è rifiutata col codice 415 e il numero di registro della prima. Le ricevute in
PDF stanno solo nel portale.
"""
from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

from ..._xml import parse_untrusted
from ...errors import (
    CredentialsRejected,
    DocumentRejected,
    OutcomeUnknown,
    ProviderConfigError,
    ProviderError,
    ProviderUnreachable,
    ValidationError,
)
from ...formats.base import RenderedDocument
from ...models import Invoice
from ...naming import storable_name
from ...xades import DS_NS, SIGNER_ROLES, sign_facturae, signed_filename
from .. import _http
from .._document import document_in
from .._fields import identifier, read_path, xml_fields
from .._legacy import Late
from ..base import (
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Recovery,
    SubmissionResult,
    Transport,
    TransportConfig,
    TransportStatus,
)
from ._wsse import blames_the_caller, element, open_certificate, signed_envelope

if TYPE_CHECKING:
    from ..presets.model import ProviderPreset

__all__ = ["FaceTransport"]

_NAMESPACE = "https://webservice.face.gob.es"
_SIGNATURE = f"{{{DS_NS}}}Signature"
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_MAX_REASON = 255
#: I codici di ``resultado``. La chiamata è riuscita; FACe non riconosce chi chiama; non ce l'ha fatta
#: lei, o la piattaforma che controlla le firme; la chiamata è scritta male; non sa dire che cosa è successo.
_DONE = "0"
_NOT_ADMITTED = frozenset({"100", "105", "106", "200", "202", "300"})
_LATER = frozenset({"201", "317", "402", "403", "454"})
_MALFORMED = frozenset({"101", "102", "103", "104", "901"})
_UNEXPLAINED = "001"
#: Lo stato di una richiesta di annullamento mai fatta.
_NOT_ASKED = "4100"


class FaceTransport(Transport):
    """Il servizio web di FACe per chi ha un certificato d'integratore."""

    name = "face_webservice"
    preset_transports = ("hub",)
    default_preset = "face_webservice"
    merges_preset_extra = True
    without = frozenset({"recover"})

    @classmethod
    def simulator_credentials(cls, config: TransportConfig, preset: ProviderPreset | None) -> dict[str, Any]:
        """Chi prova senza un certificato ne ha uno di comodo, e con quello si firma anche la fattura."""
        sample = {"email": "simulator@example.com"}
        if config.extra.get("p12") or config.extra.get("p12_path"):
            return sample
        from ...simulator.services._wsse import sample_archive

        password = config.password or "simulator"
        return {**sample, "password": password, "p12": sample_archive(password), "signer_role": "emisor"}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config, preset = self.config, self.preset
        self.name = config.name or self.name
        self._url = self.route(config.base_url, live=preset.base_url if preset else None,
                               test=preset.sandbox_url if preset else None) or ""
        self._late = Late(self._gate.legacy)
        with self._late:
            _http.require_tls(self._url)
            if config.extra.get("signer_role") not in (None, "", *SIGNER_ROLES):
                raise ProviderConfigError(
                    f"{self.name}: extra['signer_role'] è uno fra {', '.join(sorted(SIGNER_ROLES))}")
            self._archive = self._read_archive()
            self._certificate = open_certificate(self._archive, config.password)

    def _read_archive(self) -> bytes:
        """Il PKCS#12. :raises ProviderConfigError: manca, o il file non si legge."""
        given, path = self.config.extra.get("p12"), self.config.extra.get("p12_path")
        if given and isinstance(given, bytes | bytearray):
            return bytes(given)
        if not path:
            raise ProviderConfigError(
                f"{self.name}: serve il certificato iscritto al portale degli integratori di FACe: il PKCS#12 in "
                "extra['p12'], o il suo percorso in extra['p12_path']")
        try:
            return Path(path).read_bytes()
        except OSError as exc:
            raise ProviderConfigError(
                f"{self.name}: il file di extra['p12_path'] non si legge ({exc.strerror})") from None

    # ── le chiamate ────────────────────────────────────────────────────
    async def _call(self, operation: str, content: str = "", *, document: bool = False) -> dict[str, Any]:
        """Una chiamata firmata, e ciò che FACe mette in ``return``.

        :raises ProviderError: FACe ha risposto un errore; la sua classe dice quale.
        """
        self._late.tell()
        envelope = signed_envelope(f'<web:{operation} xmlns:web="{_NAMESPACE}">{content}</web:{operation}>',
                                   self._certificate)
        response = await _http.request(
            "POST", self._url, content=envelope, timeout=self.config.timeout, wire=self.wire, document=document,
            keep=_is_envelope, headers={"Content-Type": "text/xml; charset=utf-8",
                                        "SOAPAction": f'"{_NAMESPACE}#{operation}"'})
        body = read_path(xml_fields(response.content), "Body")
        answer = read_path(body, f"{operation}Response.return")
        code = identifier(read_path(answer, "resultado.codigo"))
        if code == _DONE and isinstance(answer, dict):
            return answer
        if code is not None:
            raise self._refusal(code, answer, document=document)
        raw = {"status_code": response.status_code, "body": response.content[:1000].decode("utf-8", "replace")}
        why = str(read_path(body, "Fault.faultstring") or "la risposta non è quella del servizio")
        if document and not blames_the_caller(body):
            raise OutcomeUnknown(f"{self.name}: {why}. La fattura potrebbe essere stata registrata: verificare prima "
                                 "di ritrasmettere.", raw=raw)
        raise ProviderError(f"{self.name}: {why}", raw=raw)

    async def _ask(self, operation: str, content: str = "") -> dict[str, Any]:
        """Una lettura. In SOAP è una POST come le altre, ma ripeterla non cambia niente."""
        for attempt in range(_http.DEFAULT_RETRIES):
            try:
                return await self._call(operation, content)
            except ProviderUnreachable:
                await _http._sleep(_http._backoff(attempt))
        return await self._call(operation, content)

    def _refusal(self, code: str, answer: Any, *, document: bool) -> ProviderError:
        """L'errore dietro un codice di FACe."""
        why = read_path(answer, "resultado.descripcion") or "FACe non dice perché"
        if document and code == _UNEXPLAINED:
            return OutcomeUnknown(f"{self.name}: {why} [{code}]. La fattura potrebbe essere stata registrata: "
                                  "verificare prima di ritrasmettere.", raw=answer, code=code)
        kind = (CredentialsRejected if code in _NOT_ADMITTED else ProviderUnreachable if code in _LATER
                else DocumentRejected if document and code not in _MALFORMED else ProviderError)
        return kind(f"{self.name}: {why} [{code}]", raw=answer, code=code)

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Presenta la fattura. ``provider_id`` è il numero di registro (REGAGE).

        :raises ValidationError: il file non è firmato e nessuno ha chiesto di firmarlo, o manca l'email.
        :raises DocumentRejected: FACe non ha registrato la fattura; ``code`` è il suo codice.
        """
        invoice.validate()
        self._late.tell()
        content, name = self._signed(rendered)
        signed_here = content if content is not rendered.content else None
        sent = (f"<factura>{element('factura', base64.b64encode(content).decode('ascii'))}"
                f"{element('nombre', storable_name(name))}{element('mime', 'application/xml')}</factura>")
        try:
            answer = await self._call(
                "enviarFactura", f"<request>{element('correo', self._address(rendered, invoice))}{sent}"
                                 "<anexos></anexos></request>", document=True)
            number = identifier(read_path(answer, "factura.numeroRegistro"))
            if number is None:
                raise OutcomeUnknown(f"{self.name}: la risposta non porta il numero di registro. La fattura potrebbe "
                                     "essere stata registrata: verificare prima di ritrasmettere.", raw=answer)
        except OutcomeUnknown as exc:
            if signed_here:  # è l'originale, se FACe l'ha presa
                exc.raw["transmitted"] = base64.b64encode(signed_here).decode("ascii")
            raise
        return SubmissionResult(
            transport=self.name, status=STATUS_SUBMITTED, provider_id=number, filename=name, raw=answer,
            message="Registrata in FACe. Che cosa ne fa l'ente lo dice lo stato", transmitted=signed_here)

    def _signed(self, rendered: RenderedDocument) -> tuple[bytes, str]:
        """Il file firmato e il suo nome."""
        try:
            root = parse_untrusted(rendered.content)
        except ET.ParseError as exc:
            raise ValidationError(f"{self.name}: il file non è un XML. FACe vuole la firma dentro la fattura, non una "
                                  "busta .p7m") from exc
        if next(root.iter(_SIGNATURE), None) is not None:
            return rendered.content, rendered.filename
        if root.tag.rpartition("}")[2] != "Facturae":
            raise ValidationError(f"{self.name}: la fattura non è firmata, e qui si firma solo una Facturae")
        role = self.config.extra.get("signer_role")
        if not role:
            raise ValidationError(
                f"{self.name}: la fattura non è firmata. Firmarla prima con einvoice.xades.sign_facturae, o dire in "
                "extra['signer_role'] a che titolo firma chi manda: 'emisor' per le proprie fatture, 'tercero' per "
                "quelle di altri.")
        return (sign_facturae(rendered.content, self._archive, self.config.password, role=role,
                              signing_time=self._now()), signed_filename(rendered.filename))

    def _address(self, rendered: RenderedDocument, invoice: Invoice) -> str:
        """L'email a cui FACe scrive quando la fattura cambia stato."""
        found = str(self.config.extra.get("email") or document_in(rendered, invoice).seller.email or "").strip()
        if not _EMAIL.fullmatch(found):
            raise ValidationError(f"{self.name}: serve un indirizzo email, a cui FACe scrive i cambi di stato: quello "
                                  "del venditore nella fattura, o extra['email']")
        return found

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """FACe non ha una ricerca: se la fattura c'è già lo dice rifiutando la seconda."""
        return Recovery.unknown(
            f"{self.name}: FACe non ha un modo di cercare una fattura. Rimandarla non ne crea una seconda: se la prima "
            "era arrivata l'errore ha il codice 414 o 415, e nel testo c'è il suo numero di registro, da cui si legge "
            "lo stato.")

    # ── dopo l'invio ───────────────────────────────────────────────────
    async def check_access(self) -> bool:
        """Chiede l'elenco degli stati, che non ha parametri: prova la firma e l'iscrizione del certificato."""
        await self._ask("consultarEstados")
        return True

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """A che punto è la fattura presso l'ente, e la richiesta di annullarla, se c'è."""
        answer = await self._ask("consultarFactura", element("numeroRegistro", provider_id))
        code = identifier(read_path(answer, "factura.tramitacion.codigo"))
        if code is None:
            raise ProviderError(f"{self.name}: la risposta non porta lo stato della fattura", raw=answer)
        said = [_said(read_path(answer, "factura.tramitacion"))]
        if read_path(answer, "factura.anulacion.codigo") not in (None, "", _NOT_ASKED):
            said.append(_said(read_path(answer, "factura.anulacion")))
        words = (self.preset.extra if self.preset else {}).get("status_map") or {}
        words = {**words, **(self.config.extra.get("status_map") or {})}
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=words.get(code, STATUS_UNKNOWN), sdi_status=code,
            message=". ".join(filter(None, said)) or None, raw=answer)

    async def request_cancellation(self, provider_id: str, reason: str) -> str:
        """Chiede all'ente di annullare una fattura, e restituisce la risposta di FACe.

        Decide l'ente. Finché non risponde la fattura va avanti, e :meth:`fetch_status` dice anche a
        che punto è la richiesta.

        :raises ValueError: il motivo manca, o passa i 255 caratteri.
        """
        why = " ".join(reason.split())
        if not 0 < len(why) <= _MAX_REASON:
            raise ValueError(f"{self.name}: il motivo è obbligatorio, e arriva a {_MAX_REASON} caratteri")
        answer = await self._call("anularFactura", element("numeroRegistro", provider_id) + element("motivo", why))
        return str(read_path(answer, "factura.mensaje") or "")


def _is_envelope(response: Any) -> bool:
    """Un errore scritto in SOAP. FACe non dice con quale stato HTTP risponde: SOAP 1.1 vuole 500."""
    return response.status_code in (400, 500) and b"Envelope" in response.content


def _said(state: Any) -> str:
    """Uno stato a parole, col motivo di chi l'ha deciso."""
    return ": ".join(str(value) for name in ("descripcion", "motivo") if (value := read_path(state, name)))
