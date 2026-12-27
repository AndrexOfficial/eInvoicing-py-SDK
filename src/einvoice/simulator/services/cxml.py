"""SAP Business Network (Ariba) e Coupa: il messaggio cXML, la risposta, gli stati del cliente, la coda.

Le forme sono quelle di https://xml.cxml.org/current/cXMLReferenceGuide.pdf,
https://help.sap.com/doc/225179e7ec894118bc1d97cc28b66d15/2608/en-US/cxmlSolutions.pdf e
https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/supplier-integration-resources/cxml-examples/invoice-cxml-transmission-error-codes,
lette il 2026-12-26. SAP risponde con un 200 e dice l'esito in ``Status``; Coupa lo ripete nello stato HTTP.

Sono nostri, perché le pagine non li dicono:

* i passi di una fattura, che sono quelli di Peppol. Le sue regole qui non valgono;
* lo stato ``rejected`` di una fattura che non passa le regole del cliente: SAP lo dice soltanto per email;
* l'indirizzo da cui si scarica la coda (SAP dice solo che è un altro) e il codice di un messaggio che si legge ma
  a cui manca qualcosa;
* la risposta di Coupa a un ``payloadID`` già visto, che qui è la prima.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import ClassVar
from xml.etree import ElementTree as ET

from ...errors import EInvoiceError
from ...formats import get_renderer
from ...mock.model import MockEvent
from ...models import Invoice
from ..model import SimRequest, SimResponse, text_response, xml_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import COMMON_OPERATIONS, Plan
from ._cxml_invoice import Message, Refused, day_in, extrinsics_in, invoice_in, orders_in, read_message
from ._links import origin_of
from .base import Settings, Webhook, keep
from .hub import HubService

__all__ = ["CoupaService", "SapBusinessNetworkService"]

_XML = "text/xml; charset=UTF-8"
_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
#: Un paese che non c'è: la rete è la stessa per tutti, senza le regole nazionali di chi emette.
_NOWHERE = "XX"
#: L'identità della rete di SAP.
_NETWORK = "AN01000000001"
_UPDATE = "StatusUpdateRequest"
#: Che cosa chiede un messaggio a SAP.
_ASKED = {"ProfileRequest": "access", "InvoiceDetailRequest": "send", "GetPendingRequest": "queue",
          "DataRequest": "download"}
_CREDITS = ("creditMemo", "lineLevelCreditMemo")
#: Un passo della rete → ``InvoiceStatus/@type``. Gli altri passi con un esito sono uno scarto.
_STATES = {"AS4": "processing", "IMR-AB": "processing", "IMR-AP": "reconciled", "IMR-PD": "paid"}
#: Il nome di un allegato, per SAP: «70 seven-bit characters».
_FILENAME = re.compile(r"[A-Za-z0-9._-]{1,70}")
#: Ciò che la DTD 1.2.020 non ha.
_LATER = ("InvoiceItemModifications", "InvoiceHeaderModifications", "TotalCharges", "TotalAllowances",
          "TotalAmountWithoutTax", "InvoiceDetailItemReferenceIndustry")


def _written(root: ET.Element, version: str, after: str = "") -> bytes:
    """Un messaggio con la sua DTD. ``after`` è ciò che segue la dichiarazione."""
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<!DOCTYPE cXML SYSTEM "http://xml.cxml.org/schemas/cXML/{version}/cXML.dtd">{after}\n'
            f"{ET.tostring(root, encoding='unicode')}").encode()


def _credential(parent: ET.Element, who: str, identity: tuple[str, str], secret: str = "") -> None:
    credential = ET.SubElement(ET.SubElement(parent, who), "Credential", domain=identity[0])
    ET.SubElement(credential, "Identity").text = identity[1]
    if secret:
        ET.SubElement(credential, "SharedSecret").text = secret


class CxmlService(HubService):
    """Ciò che le due reti simulate fanno nello stesso modo."""

    operations = COMMON_OPERATIONS  # type: ignore[assignment]
    #: Dove si manda una fattura, e la DTD con cui la rete risponde.
    place = ""
    version = "1.2.046"
    #: Perché un messaggio è respinto (:class:`Refused`) → il codice e la frase della rete.
    refusals: ClassVar[dict[str, tuple[int, str]]] = {}
    #: Le frasi di chi non può entrare.
    phrases: ClassVar[dict[int, str]] = {}

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        network.environment.enforce_rules = False

    def route(self, request: SimRequest) -> str | None:
        return "send" if request.method == "POST" and request.path.endswith(self.place) else None

    def authorized(self, request: SimRequest) -> bool:
        """Il segreto sta nel messaggio. Uno che non si legge passa, e chi lo apre dice perché lo respinge."""
        message = read_message(request)
        return message is None or (self.accepts("company_id", message.identity("Sender")[1])
                                   and self.accepts("api_key", message.secret))

    # ── le risposte ───────────────────────────────────────────────────
    def _stamp(self) -> str:
        return self.network.now().isoformat(timespec="milliseconds")

    def _response(self, code: int, text: str, said: str = "", content: ET.Element | None = None) -> bytes:
        """Una ``Response`` col suo ``Status``."""
        root = ET.Element("cXML", payloadID=f"{self.network.ids.text()}@simulator", timestamp=self._stamp())
        response = ET.SubElement(root, "Response")
        ET.SubElement(response, "Status", code=str(code), text=text).text = said or None
        if content is not None:
            response.append(content)
        return _written(root, self.version)

    def told(self, code: int, text: str, said: str = "", content: ET.Element | None = None) -> SimResponse:
        return xml_response(self._response(code, text, said, content), mime=_XML)

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        """Chi sbaglia indirizzo, chi bussa troppo e un servizio fermo non hanno un cXML in risposta."""
        if status in (404, 429) or status >= 500:
            return text_response(message, status, "text/plain; charset=utf-8")
        return self.told(status, self.phrases.get(status, "Bad Request"), message)

    def account(self, request: SimRequest) -> SimResponse:
        return self.answer(request, "access", Plan())

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        message = read_message(request)
        try:
            if message is None:
                raise Refused("unreadable", "il corpo non è un cXML con la dichiarazione della sua DTD")
            message.check()
            return self.reply(message, request, operation, plan)
        except Refused as exc:
            code, text = self.refusals[exc.kind]
            return self.told(code, text, str(exc))

    def reply(self, message: Message, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        raise NotImplementedError

    # ── una fattura ───────────────────────────────────────────────────
    def _kept(self, message: Message, invoice: Invoice, plan: Plan, key: str) -> SimulatedDocument:
        """Affida la fattura alla rete, riscritta in un formato che lei legge."""
        try:
            content = get_renderer("ubl").render(invoice).content
        except EInvoiceError:
            content = ET.tostring(message.root)
        submission = self.network.submit(content, filename="invoice.xml", plan=plan, standard="ubl", country=_NOWHERE)
        # Restano i rilievi chiesti dallo scenario: quelli di Peppol su questa rete non contano.
        submission.findings = [one for one in submission.findings
                               if one.rule_set == "mock" and one.code != "MOCK-UNREADABLE"]
        return self.network.remember(
            key, submission, plan, number=invoice.number, day=invoice.date, customer=message.identity("To"),
            supplier=message.identity("From"), secret=message.secret, files=dict(message.files))

    @staticmethod
    def _check_files(message: Message) -> None:
        """Ogni file è citato nel messaggio, e ogni file citato c'è."""
        cited = {(url.text or "").strip().removeprefix("cid:") for url in message.root.iter("URL")}
        if cited != set(message.files):
            raise Refused("files", "i file citati nel messaggio non sono quelli che lo accompagnano")


# ── SAP Business Network ───────────────────────────────────────────────────


class SapBusinessNetworkService(CxmlService):
    """Gli indirizzi, le fatture, gli stati e la coda di un conto fornitore."""

    operations = (*COMMON_OPERATIONS, "queue", "download")  # type: ignore[assignment]
    place = "/service/transaction/cxml.asp"
    #: Da dove si scaricano i messaggi in coda.
    data_place = "/service/transaction/data.asp"
    refusals: ClassVar[dict[str, tuple[int, str]]] = {
        "unreadable": (406, "Not Acceptable"), "version": (450, "Not Implemented"),
        **dict.fromkeys(("schema", "reference", "attributes", "files"), (400, "Bad Request"))}
    phrases: ClassVar[dict[int, str]] = {401: "Unauthorized", 403: "Forbidden"}

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: Numero annunciato → quando, e i messaggi che contiene.
        self._announced: dict[str, tuple[datetime, tuple[str, ...]]] = {}
        self._deleted: dict[str, bool] = {}

    def route(self, request: SimRequest) -> str | None:
        message = read_message(request)
        operation = _ASKED.get(message.asks, "send") if message else "send"
        place = self.data_place if operation == "download" else self.place
        return operation if request.method == "POST" and request.path.endswith(place) else None

    def reply(self, message: Message, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "access":
            return self._profile(request)
        if operation == "queue":
            return self._pending(message)
        return self._handed(message) if operation == "download" else self._invoice(message, plan)

    def _profile(self, request: SimRequest) -> SimResponse:
        """Dove si manda ogni tipo di messaggio."""
        start, profile = origin_of(request) + request.path.removesuffix(self.place), ET.Element(
            "ProfileResponse", effectiveDate=self._stamp())
        for name in _ASKED:
            transaction = ET.SubElement(profile, "Transaction", requestName=name)
            ET.SubElement(transaction, "URL").text = start + (
                self.data_place if name == "DataRequest" else self.place)
        return self.told(200, "OK", content=profile)

    # ── l'invio ───────────────────────────────────────────────────────
    def _invoice(self, message: Message, plan: Plan) -> SimResponse:
        """«If the payloadID is not unique, the invoice is not generated and no error message appears»."""
        if message.payload_id not in self._keys:
            self._check(message)
            keep(self._keys, message.payload_id,
                 self._kept(message, invoice_in(message.request), plan, message.payload_id))
        return self.told(201, "Accepted", "Acknowledged")

    def _check(self, message: Message) -> None:
        """Ciò che la guida di SAP pretende da ogni fattura."""
        request, header = message.request, message.request.find("InvoiceDetailRequestHeader")
        if message.dtd != "InvoiceDetail" or header is None:
            raise Refused("schema", "non è un documento della DTD InvoiceDetail")
        more, purpose = extrinsics_in(header), header.get("purpose")
        if more.get("invoiceSourceDocument") != "NoOrderInformation" and any(
                not order and not contract for order, contract in orders_in(request)):
            raise Refused("reference", "alcune righe non citano né un ordine né un contratto")
        if not more.get("supplierVatID") and any(tax.get("category") == "vat" for tax in request.iter("TaxDetail")):
            raise Refused("attributes", "manca supplierVatID, la partita IVA del fornitore")
        if purpose != "standard" and header.find("InvoiceIDInfo") is None:
            raise Refused("reference", "manca la fattura originale")
        if purpose in _CREDITS and header.find("PaymentTerm") is not None:
            raise Refused("attributes", "una nota di credito non ha termini di pagamento")
        indicator = header.find("InvoiceDetailLineIndicator")
        if purpose == "lineLevelDebitMemo" and (indicator is None or indicator.get("isPriceAdjustmentInLine") != "yes"):
            raise Refused("attributes", "una nota di debito è una variazione di prezzo: isPriceAdjustmentInLine")
        self._check_files(message)
        if any(file.disposition != "attachment" or _FILENAME.fullmatch(file.filename) is None
               for file in message.files.values()):
            raise Refused("files", "un allegato non ha Content-Disposition, o il suo nome non è ammesso")

    # ── gli stati del cliente ─────────────────────────────────────────
    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        """Un messaggio per ogni passo. Un tentativo di recapito non è uno stato della fattura."""
        return [self._update(document, event) for event in self.network.notified(document) if event.key != "RETRY"]

    def _update(self, document: SimulatedDocument, event: MockEvent) -> Webhook:
        """Lo stato di una fattura, come lo manda SAP: col segreto di chi lo riceve."""
        notes, state = document.notes, _STATES.get(event.key, "rejected")
        mark = hashlib.sha256(f"{document.key}/{event.key}".encode()).hexdigest()[:32]
        root = ET.Element("cXML", payloadID=f"{mark}@simulator", timestamp=event.at.isoformat(timespec="seconds"))
        header = ET.SubElement(root, "Header")
        _credential(header, "From", notes["customer"])
        _credential(header, "To", notes["supplier"])
        _credential(header, "Sender", ("NetworkID", _NETWORK), notes["secret"])
        ET.SubElement(header[-1], "UserAgent").text = "SAP Business Network"
        update = ET.SubElement(ET.SubElement(root, "Request", deploymentMode="test"), _UPDATE)
        ET.SubElement(update, "DocumentReference", payloadID=document.key)
        ET.SubElement(update, "Status", {"code": "200", "text": "OK", _LANG: "en"})
        status = ET.SubElement(update, "InvoiceStatus", type=state)
        ET.SubElement(status, "InvoiceIDInfo", invoiceID=notes["number"],
                      invoiceDate=f"{notes['day'].isoformat()}T00:00:00+00:00")
        if state == "rejected":
            ET.SubElement(status, "Comments", {_LANG: "it"}).text = event.message
        body = _written(root, self.version)
        return Webhook(document.key, event.key, event.at, {"body": body, "content_type": _XML}, body,
                       {"Content-Type": _XML})

    # ── la coda ───────────────────────────────────────────────────────
    def _queue(self) -> dict[str, bytes]:
        """I messaggi non ancora cancellati, dal più vecchio."""
        hooks = [hook for document in self.network.documents.values() for hook in self.webhooks(document)]
        return {key: hook.body for hook in sorted(hooks, key=lambda one: one.at)
                if (key := f"{hook.provider_id}/{hook.kind}") not in self._deleted}

    def _pending(self, message: Message) -> SimResponse:
        """Il numero sotto cui stanno i messaggi in attesa. Quelli annunciati fino a ``lastReceivedTimestamp`` si
        cancellano."""
        asked = message.request
        until = asked.get("lastReceivedTimestamp")
        if until:
            day_in(until, "lastReceivedTimestamp")
            for number, (at, keys) in list(self._announced.items()):
                if at <= datetime.fromisoformat(until):
                    for key in keys:
                        keep(self._deleted, key, True)
                    del self._announced[number]
        wanted, most = [(one.text or "").strip() for one in asked.iterfind("MessageType")], asked.get("maxMessages", "")
        waiting = tuple(self._queue())[:int(most) if most.isdigit() else None] if _UPDATE in wanted else ()
        if not waiting:
            return self.told(200, "OK")
        pending, mark = ET.Element("GetPendingResponse"), f"{self.network.ids.text()}@simulator"
        inner = ET.SubElement(pending, "cXML", payloadID=mark, timestamp=self._stamp())
        header, network = ET.SubElement(inner, "Header"), ("NetworkID", _NETWORK)
        for who, identity in (("From", network), ("To", message.identity("From")), ("Sender", network)):
            _credential(header, who, identity)
        ET.SubElement(header[-1], "UserAgent").text = "ANCXMLDispatcher"
        number = self.network.ids.small_number()
        available = ET.SubElement(ET.SubElement(inner, "Message"), "DataAvailableMessage")
        ET.SubElement(available, "InternalID", domain="PendingMessages").text = number
        keep(self._announced, number, (datetime.fromisoformat(self._stamp()), waiting))
        return self.told(200, "OK", content=pending)

    def _handed(self, message: Message) -> SimResponse:
        """I messaggi sotto un numero, in un corpo a più parti. Si possono riscaricare finché non si cancellano."""
        number, queue = (message.request.findtext("InternalID") or "").strip(), self._queue()
        if number not in self._announced:
            raise Refused("reference", "sotto questo numero non c'è niente")
        bodies = [queue[key] for key in self._announced[number][1] if key in queue]
        data = ET.Element("DataResponse")
        for place in range(len(bodies)):
            ET.SubElement(ET.SubElement(data, "Attachment"), "URL").text = f"cid:{number}.{place}@simulator"
        pieces = [(f"{number}@simulator", self._response(200, "OK", content=data)),
                  *((f"{number}.{place}@simulator", body) for place, body in enumerate(bodies))]
        boundary = f"----=_Part_0_{number}"
        content = b"".join(f"--{boundary}\r\nContent-Type: {_XML}\r\nContent-ID: <{name}>\r\n\r\n".encode() + piece
                           + b"\r\n" for name, piece in pieces) + f"--{boundary}--\r\n".encode()
        return SimResponse(200, {"Content-Type": f'multipart/mixed; boundary="{boundary}"'}, content)


# ── Coupa ──────────────────────────────────────────────────────────────────


class CoupaService(CxmlService):
    """L'istanza di un cliente."""

    place = "/cxml/invoices"
    version = "1.2.020"
    refusals: ClassVar[dict[str, tuple[int, str]]] = {
        "unreadable": (406, "Could not parse cXML document"),
        "schema": (406, "Request did not validate successfully with DTD"),
        "version": (450, "cXML Version of document is not supported"),
        "reference": (417, "Invalid order/document reference"), "attributes": (417, "Invalid attributes in document"),
        "files": (500, "Server could not build invoice")}
    phrases: ClassVar[dict[int, str]] = {401: "Invalid credentials", 403: "cXML invoicing not allowed for supplier"}

    def told(self, code: int, text: str, said: str = "", content: ET.Element | None = None) -> SimResponse:
        """Lo stato HTTP è quello di ``Status``. Nell'esempio pubblicato la dichiarazione è seguita da «;»."""
        body = self._response(code, text, said, content).replace(b'cXML.dtd">', b'cXML.dtd">;', 1)
        return xml_response(body, code, "application/xml; charset=utf-8")

    def reply(self, message: Message, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        document = self._keys.get(message.payload_id)
        if document is None:
            self._check(message, request)
            invoice, documents = invoice_in(message.request), self.network.documents.values()
            if any(not one.rejected and one.notes["number"] == invoice.number for one in documents):
                raise Refused("attributes", "the invoice number has already been used for this supplier")
            document = self._kept(message, invoice, plan, self.network.ids.small_number())
            why = self._not_sent(document)
            if why:
                raise Refused("attributes", why)
            keep(self._keys, message.payload_id, document)
        return self.told(200, "OK", f"Successful - invoice id: {document.key}")

    def _check(self, message: Message, request: SimRequest) -> None:
        """Ciò che le pagine di Coupa pretendono da ogni fattura."""
        asked, header = message.request, message.request.find("InvoiceDetailRequestHeader")
        if message.dtd != "InvoiceDetail" or header is None or any(asked.find(f".//{name}") is not None
                                                                   for name in _LATER):
            raise Refused("schema", f"non è un documento della DTD InvoiceDetail {self.version}")
        if message.version != self.version:
            raise Refused("version", f"gli esempi di Coupa sono della versione {self.version}")
        if any(not order and not contract for order, contract in orders_in(asked)):
            raise Refused("reference", "ogni riga risponde a un ordine o a un contratto")
        if header.get("purpose") in _CREDITS:
            fields = {one.get("identifier") for one in header.iterfind("Extrinsic[@name='CustomFields']/IdReference")}
            if header.find("DocumentReference") is None or not {"original_invoice", "original_invoice_date"} <= fields:
                raise Refused("reference", "manca la fattura originale")
            if not extrinsics_in(header).get("CreditReason"):
                raise Refused("attributes", "manca CreditReason")
        if any(mark in "".join(asked.itertext()) for mark in "™®©"):
            raise Refused("unreadable", "un carattere speciale va scritto in un altro modo")
        if message.files and not _well_split(request):
            raise Refused("files", "i separatori delle parti non finiscono con CRLF")
        self._check_files(message)


def _well_split(request: SimRequest) -> bool:
    """Ogni separatore di un ``multipart`` sta su una riga sua, chiusa da CRLF."""
    found = re.search(r'boundary="?([^";]+)', request.header("Content-Type"))
    first, *pieces = request.body.split(f"--{found[1]}".encode()) if found else [b"", b""]
    return first == b"" and all(piece.startswith((b"\r\n", b"--\r\n")) for piece in pieces) and all(
        piece.endswith(b"\r\n") for piece in pieces[:-1])
