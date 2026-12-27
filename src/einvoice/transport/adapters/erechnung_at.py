"""e-Rechnung.gv.at: la fattura alle amministrazioni pubbliche austriache, dal servizio web.

Il contratto è la pagina https://www.erechnung.gv.at/erb/en_GB/tec_delivery_ws coi suoi due WSDL,
``erb-in-invoice-201`` per l'invio e ``erb-out-invoice-callback-100`` per l'esito, letti il 2026-12-26.

* **Un'operazione sola**, ``deliverInvoice``: una fattura o una nota di credito in UBL 2.1 per chiamata.
  L'utente e la password sono quelli del «Webservice-Konto» aperto nel portale USP, e stanno nella busta.
* **Due controlli.** Quello tecnico è nella risposta: un errore vuol dire che la fattura non è stata
  presentata. Quello sul contenuto (l'ordine, chi riceve) viene dopo, e il suo esito arriva una volta sola:
  per email, o con una chiamata a ``extra["callback_url"]`` che si legge con
  :meth:`ErechnungAtTransport.parse_notification`.
* **L'email** è quella del venditore nella fattura, e ``extra["email"]`` la sostituisce.
* **Gli allegati** della UBL viaggiano anche accanto a lei: il portale guarda quelli dentro il file solo
  quando arriva da Peppol.

Non c'è un modo di chiedere lo stato, di cercare una fattura o di riceverne.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import re
from pathlib import PurePath
from typing import Any, ClassVar
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
from xml.sax.saxutils import quoteattr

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
from ...formats.ubl import CAC, CBC, CN_NS, INV_NS
from ...lifecycle import Notification, NotificationType
from ...models import Invoice
from ...naming import storable_name
from .. import _http
from .._fields import identifier, read_path, xml_fields
from .._hub_inbound import document_bytes, moment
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
from ..inbound import Evidence
from ._wsse import blames_the_caller, element, user_envelope

__all__ = ["ErechnungAtTransport"]

_NAMESPACE = "http://erb.eproc.brz.gv.at/ws/invoicedelivery/201306/"
_UBL = {"cac": CAC, "cbc": CBC}
_ROOTS = (f"{{{INV_NS}}}Invoice", f"{{{CN_NS}}}CreditNote")
_ATTACHED = "cac:AdditionalDocumentReference/cac:Attachment/cbc:EmbeddedDocumentBinaryObject"
_SELLER = "cac:AccountingSupplierParty/cac:Party"
#: Ciò che il portale vuole in ogni fattura, oltre alle regole della norma: come si chiama qui, e dove sta nel file.
_WANTED = {
    "il riferimento dell'ordine (un DocumentReference di tipo order)": ("cac:OrderReference/cbc:ID",),
    "il numero di fornitore (tax_code del venditore)": (f"{_SELLER}/cac:PartyIdentification/cbc:ID",),
    "l'email del venditore": (f"{_SELLER}/cac:Contact/cbc:ElectronicMail",),
    "la data o il periodo della prestazione (period_start e period_end delle righe)": (
        "cac:Delivery/cbc:ActualDeliveryDate", "cac:InvoicePeriod/*", "cac:InvoiceLine/cac:InvoicePeriod/*",
        "cac:CreditNoteLine/cac:InvoicePeriod/*"),
}
_DECLARATION = re.compile(rb"""<\?xml\s[^>]*?(?:encoding\s*=\s*["']([A-Za-z][\w.\-]*)["'][^>]*)?\?>""")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_LANGUAGES = ("de", "en")
_FORMATS = (".pdf", ".png", ".xls", ".xlsx", ".xml")
_MAX_ATTACHMENTS, _MAX_BYTES = 200, 15_000_000
#: Le porte a cui il portale consegna l'esito: le altre, 443 compresa, le chiude lui.
_PORTS = frozenset((8080, 8412, *range(44300, 44400), *range(58700, 58800)))
#: Una fattura vuota: il portale la controlla, la trova sbagliata, e così dice che chi chiama è ammesso.
_EMPTY = f'<?xml version="1.0" encoding="UTF-8"?><Invoice xmlns="{INV_NS}"/>'.encode()


class ErechnungAtTransport(Transport):
    """Il servizio web 2.0 di e-Rechnung.gv.at."""

    name = "erechnung_at"
    preset_transports = ("hub",)
    default_preset = "erechnung_at"
    merges_preset_extra = True
    without = frozenset({"status", "recover"})
    simulator_defaults: ClassVar[dict[str, Any]] = {
        "username": "simulator", "password": "simulator",
        "callback_url": "https://simulator.example.com:8412/erechnung"}

    def __init__(self, config: TransportConfig):
        super().__init__(config)
        config, preset = self.config, self.preset
        self.name = config.name or self.name
        self._url = self.route(config.base_url, live=preset.base_url if preset else None,
                               test=preset.sandbox_url if preset else None) or ""
        self._callback = str(config.extra.get("callback_url") or "")
        self._late = Late(self._gate.legacy)
        with self._late:
            _http.require_tls(self._url)
            self._check_options()

    def _check_options(self) -> None:
        """:raises ProviderConfigError: un'opzione che il portale rifiuterebbe, o da cui l'esito non arriverebbe."""
        extra = self.config.extra
        if extra.get("language") not in (None, "", *_LANGUAGES):
            raise ProviderConfigError(f"{self.name}: extra['language'] è uno fra {', '.join(_LANGUAGES)}")
        if extra.get("email") and not _EMAIL.fullmatch(str(extra["email"])):
            raise ProviderConfigError(f"{self.name}: extra['email'] non è un indirizzo email")
        try:
            where = urlsplit(self._callback)
            reached = not self._callback or (where.scheme == "https" and where.port in _PORTS)
        except ValueError:
            reached = False
        if not reached:
            raise ProviderConfigError(
                f"{self.name}: extra['callback_url'] è un indirizzo https su una porta che il portale chiama: 8080, "
                "8412, da 44300 a 44399, da 58700 a 58799. Un certificato autofirmato basta.")

    # ── la chiamata ────────────────────────────────────────────────────
    async def _deliver(self, content: bytes, root: ET.Element | None, *, document: bool) -> dict[str, Any]:
        """``deliverInvoice``, e ciò che il portale scrive in ``Success``. Con ``document=False`` controlla e basta.

        :raises DocumentRejected: il controllo tecnico ha trovato un errore. La fattura non è stata presentata.
        :raises ProviderError: la chiamata non è riuscita; la classe dice perché.
        """
        self._late.tell()
        encoded = base64.b64encode(content).decode("ascii")
        envelope = user_envelope(
            f'<deliverInvoiceInvoiceInput xmlns="{_NAMESPACE}"><Invoice encoding="{_encoding(content)}">{encoded}'
            f"</Invoice>{self._attachments(root)}{self._settings(test=not document)}</deliverInvoiceInvoiceInput>",
            self.config.username or "", (self.config.password or "").strip())
        if len(envelope) > _MAX_BYTES:
            raise ValidationError(f"{self.name}: con gli allegati la richiesta passa i 15 MB. Da lì il portale la "
                                  "vuole a pezzi, e questo pacchetto non lo fa.")
        response = await _http.request(
            "POST", self._url, content=envelope, timeout=self.config.timeout, wire=self.wire, document=document,
            keep=lambda answer: answer.status_code in (302, 412, 500),
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '"deliverInvoice"'})
        body = read_path(xml_fields(response.content), "Body")
        told = read_path(body, "deliverInvoiceInvoiceOutput")
        if isinstance(told, dict) and "Error" in told:
            raise self._refusal(told)
        done = read_path(told, "Success")
        if isinstance(done, dict):
            return done
        raise self._unexplained(response, body, document=document)

    def _refusal(self, told: dict[str, Any]) -> DocumentRejected:
        """Il controllo tecnico non è passato."""
        code, why = _errors(told["Error"])
        return DocumentRejected(f"{self.name}: la fattura non è stata presentata. {why}", raw=told, code=code)

    def _unexplained(self, response: Any, body: Any, *, document: bool) -> ProviderError:
        """Una risposta che non è né un sì né un no: gli stati HTTP sono spiegati nella pagina del servizio."""
        raw = {"status_code": response.status_code, "body": response.content[:1000].decode("utf-8", "replace")}
        if response.status_code == 302:
            return CredentialsRejected(
                f"{self.name}: il portale USP non ammette questo utente: non esiste, la password è sbagliata, o gli "
                "manca il permesso «e-Rechnung.gv.at Webservice» (con la «(T)» in fondo per la prova). Dopo quattro "
                "password sbagliate l'utente si blocca, e si sblocca solo da USP.", raw=raw)
        if response.status_code == 412:
            return ProviderUnreachable(f"{self.name}: errore interno di e-Rechnung.gv.at, che chiede di riprovare. La "
                                       "fattura non è stata presa.", raw=raw)
        fault = read_path(body, "Fault")
        said = read_path(fault, "detail.deliverInvoiceInvoiceFault.Message") or read_path(fault, "faultstring")
        why = "; ".join(map(str, said)) if isinstance(said, list) else str(said or "")
        if not why:
            why = "la risposta non è quella del servizio" if response.status_code != 500 else (
                "errore 500 senza un motivo. All'utente può mancare il permesso per il servizio")
        if document and not blames_the_caller(body):
            return OutcomeUnknown(f"{self.name}: {why}. La fattura potrebbe essere stata presentata: verificare prima "
                                  "di ritrasmettere.", raw=raw)
        return ProviderError(f"{self.name}: {why}", raw=raw)

    # ── l'invio ────────────────────────────────────────────────────────
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Presenta la fattura. ``provider_id`` è il ``DocumentID`` del portale, lo stesso che porta la notifica.

        :raises ValidationError: il file non è una UBL, o ha un allegato che il portale non prende.
        :raises DocumentRejected: il controllo tecnico ha trovato un errore. La fattura non è stata presentata.
        """
        invoice.validate()
        self._late.tell()
        root = self._read(rendered.content)
        answer = await self._deliver(rendered.content, root, document=True)
        number = identifier(answer.get("DocumentID"))
        if number is None:
            raise OutcomeUnknown(f"{self.name}: la risposta non porta l'identificativo. La fattura potrebbe essere "
                                 "stata presentata: verificare prima di ritrasmettere.", raw=answer)
        lacking = [name for name, places in _WANTED.items() if all(root.find(at, _UBL) is None for at in places)]
        said = [f"Ha superato il controllo tecnico. L'esito di quello sul contenuto arriva {self._where()}"]
        if lacking:
            said.append(f"Nel file mancano dati che e-Rechnung.gv.at vuole: {', '.join(lacking)}")
        return SubmissionResult(transport=self.name, status=STATUS_SUBMITTED, provider_id=number, raw=answer,
                                filename=rendered.filename, message=". ".join(said))

    def _where(self) -> str:
        return "a extra['callback_url']" if self._callback else "per email"

    def _read(self, content: bytes) -> ET.Element:
        """La radice della UBL. :raises ValidationError: il file non è come lo vuole il portale."""
        try:
            root = parse_untrusted(content)
        except ET.ParseError:
            root = None
        if root is None or root.tag not in _ROOTS or not _DECLARATION.match(content):
            raise ValidationError(f"{self.name}: il portale prende una fattura o una nota di credito in UBL 2.1, che "
                                  "cominci con la dichiarazione XML e senza BOM")
        return root

    def _attachments(self, root: ET.Element | None) -> str:
        """Gli allegati che il file ha dentro, come li vuole il servizio.

        :raises ValidationError: uno che il portale non prende. Con lui rifiuterebbe la fattura intera.
        """
        written = []
        for position, holder in enumerate(() if root is None else root.iterfind(_ATTACHED, _UBL), start=1):
            name = storable_name(holder.get("filename") or "")
            kind = PurePath(name).suffix.lower()
            try:
                content = base64.b64decode(holder.text or "")
            except binascii.Error:
                content = b""
            if kind not in _FORMATS or not content:
                raise ValidationError(f"{self.name}: l'allegato {position} è vuoto o non ha uno dei formati ammessi: "
                                      f"{', '.join(_FORMATS)}")
            encoding = f' encoding="{_encoding(content)}"' if kind == ".xml" else ""
            written.append(f"<EmbeddedAttachment name={quoteattr(name)}{encoding}>"
                           f"{base64.b64encode(content).decode('ascii')}</EmbeddedAttachment>")
        if len(written) > _MAX_ATTACHMENTS:
            raise ValidationError(f"{self.name}: il portale prende al massimo {_MAX_ATTACHMENTS} allegati")
        return "".join(written)

    def _settings(self, *, test: bool) -> str:
        """``Settings``: la lingua dei messaggi, e dove va l'esito. Un controllo non ha un esito da mandare."""
        extra = self.config.extra
        marks = f' test="{str(test).lower()}"' + (f' language="{extra["language"]}"' if extra.get("language") else "")
        inside = ""
        if self._callback and not test:
            inside += f'<Callback url={quoteattr(self._callback)} version="100"></Callback>'
        if extra.get("email") and not test:
            inside += f"<EmailSettings>{element('AlternateResponseEmail', str(extra['email']))}</EmailSettings>"
        return f"<Settings{marks}>{inside}</Settings>"

    # ── senza presentare niente ────────────────────────────────────────
    async def check_document(self, rendered: RenderedDocument) -> dict[str, Any]:
        """Il controllo tecnico del portale, senza presentare la fattura (``test="true"``).

        Restituisce ciò che il portale ha letto: il numero, l'ordine, il numero di fornitore.

        :raises DocumentRejected: il controllo ha trovato un errore.
        """
        self._late.tell()
        return await self._deliver(rendered.content, self._read(rendered.content), document=False)

    async def check_access(self) -> bool:
        """Fa controllare una fattura vuota: se il portale la giudica, ha riconosciuto chi chiama."""
        with contextlib.suppress(DocumentRejected):
            await self._deliver(_EMPTY, None, document=False)
        return True

    # ── dopo l'invio ───────────────────────────────────────────────────
    async def fetch_status(self, provider_id: str) -> TransportStatus:
        """Il portale non ha una chiamata per lo stato: da qui è sempre ``unknown``, e non parte niente."""
        return TransportStatus(
            transport=self.name, provider_id=provider_id, status=STATUS_UNKNOWN,
            message=f"e-Rechnung.gv.at non ha un servizio di stato: l'esito arriva una volta sola, {self._where()}.")

    async def recover(self, rendered: RenderedDocument, invoice: Invoice, *,
                      raw: dict | None = None) -> Recovery:
        """Il portale non ha una ricerca. Se la fattura era arrivata, il suo esito arriva comunque."""
        return Recovery.unknown(
            f"{self.name}: e-Rechnung.gv.at non ha un modo di cercare una fattura. Se era arrivata, il suo esito "
            f"arriva comunque {self._where()}, col numero della fattura: aspettarlo prima di ritrasmettere.")

    @staticmethod
    def _told(payload: dict) -> dict[str, Any] | None:
        """Ciò che dice la chiamata del portale, letto come campi."""
        body = payload.get("body")
        told = read_path(xml_fields(body), "Body.deliverInvoiceCallbackInvoiceInput") if body else None
        return told if isinstance(told, dict) else None

    def parse_notification(self, payload: dict) -> Notification | None:
        """L'esito del controllo sul contenuto, da ``{"body": bytes}`` della chiamata ricevuta. Al portale si
        risponde 200, senza corpo.

        La chiamata non è firmata: una parte segreta nell'indirizzo di ``extra["callback_url"]`` tiene fuori gli
        altri. Dopo un invio dall'esito sconosciuto la fattura si riconosce da ``raw["SupplierInvoiceNumber"]``.
        """
        told = self._told(payload)
        if told is None:
            return None
        taken = str(told.get("overallsuccess")).strip().lower() in ("true", "1")
        why = None if taken else _errors(told)[1]
        return Notification(
            type=NotificationType.DELIVERED if taken else NotificationType.REJECTED, positive=taken, message=why,
            at=moment(read_path(told, "PrintableInvoice.creation")), provider_id=identifier(told.get("DocumentID")),
            raw={name: value for name, value in told.items() if name != "PrintableInvoice"})

    def evidence_in(self, payload: dict) -> Evidence | None:
        """Il PDF che accompagna un'accettazione, dalla stessa chiamata: porta il timbro dell'arrivo, da cui decorre
        il termine di pagamento. ``None`` se non c'è."""
        told = self._told(payload)
        printed = read_path(told, "PrintableInvoice")
        content, number = document_bytes(read_path(printed, "_text")), identifier(read_path(told, "DocumentID"))
        if content is None or number is None:
            return None
        return Evidence(
            self.name, number, "receipt", content, filename=storable_name(f"{number}.pdf"),
            at=moment(printed.get("creation")), environment=self._stamp(),
            raw={name: value for name, value in printed.items() if name != "_text"})


def _encoding(content: bytes) -> str:
    """La codifica che un XML dichiara."""
    declared = _DECLARATION.match(content)
    return declared[1].decode("ascii").upper() if declared and declared[1] else "UTF-8"


def _errors(told: Any) -> tuple[str | None, str]:
    """Il primo codice e tutti i motivi degli ``ErrorDetail``."""
    listed = read_path(told, "ErrorDetail")
    details = [one for one in (listed if isinstance(listed, list) else [listed]) if isinstance(one, dict)]
    code = next((found for one in details if (found := identifier(one.get("ErrorCode")))), None)
    said = [": ".join(str(one[name]) for name in ("Field", "Message") if one.get(name))
            + (f" [{one['ErrorCode']}]" if one.get("ErrorCode") else "") for one in details]
    return code, "; ".join(said) or "Il portale non dice perché"
