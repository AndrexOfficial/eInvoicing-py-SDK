"""e-Rechnung.gv.at: il servizio web ``deliverInvoice``, e la chiamata con cui il portale dice l'esito.

Elementi, attributi e stati HTTP sono quelli della pagina https://www.erechnung.gv.at/erb/en_GB/tec_delivery_ws e
dei suoi WSDL, letti il 2026-12-26. Il controllo tecnico risponde subito: la busta, l'utente, la codifica, gli
allegati, le regole EN 16931. L'esito di quello sul contenuto è una chiamata sola all'indirizzo di
``Settings/Callback``. Senza un indirizzo, o con una porta che il portale non chiama, il portale scrive un'email: qui
non arriva niente.

Nostri sono i testi e i codici degli errori, che il portale non pubblica, dove porta un 302, e il PDF. Una fattura
senza ordine, senza numero di fornitore o senza la data della prestazione passa, perché quelle delle prove non li
hanno: il portale la rifiuta, e l'adattatore lo scrive nel messaggio dell'invio.
"""
from __future__ import annotations

import base64
import codecs
import hashlib
import re
from datetime import UTC
from typing import ClassVar
from urllib.parse import urlsplit
from xml.etree import ElementTree
from xml.sax.saxutils import escape, quoteattr

from ..._clock import european_clock
from ..._xml import parse_untrusted
from ...errors import EInvoiceError
from ...mock.model import MockEvent
from ...models import Invoice
from ...parsing import parse_invoice
from ...transport.base import STATUS_ACCEPTED, STATUS_DELIVERED
from ..model import SimRequest, SimResponse, decode_base64, text_response
from ..network import SimulatedDocument, standard_of
from ..scenarios import Plan
from . import soap
from .base import Service, Webhook
from .elements import child, local_name

__all__ = ["ErechnungAtService"]

_IN = "http://erb.eproc.brz.gv.at/ws/invoicedelivery/201306/"
_BACK = "http://erb.eproc.brz.gv.at/ws/invoicedeliverycallback/201305/"
_ENVELOPE = re.compile(rb"<(?:[\w.\-]+:)?Envelope\b[^>]*>")
_DECLARED = re.compile(rb"""<\?xml\s[^>]*?encoding\s*=\s*["']([\w.\-]+)["']""")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_MAX_ATTACHMENTS, _MAX_BYTES = 200, 15 * 1024 * 1024
#: L'inizio di ogni formato ammesso per un allegato. Un XML può cominciare in altri modi: basta che si legga.
_FORMATS = {"pdf": b"%PDF", "png": b"\x89PNG", "xls": b"\xd0\xcf\x11\xe0", "xlsx": b"PK", "xml": b""}
_PORTS = (range(8080, 8081), range(8412, 8413), range(44300, 44400), range(58700, 58800))
_PDF = b"%PDF-1.4\n%%EOF\n"


class _Refused(Exception):
    """Un no del portale: ``(codice, campo, testo)`` di ogni errore; codice e campo possono mancare."""

    def __init__(self, *errors: tuple[str, str, str]) -> None:
        super().__init__(errors)
        self.errors = errors


def _tag(name: str, value: str) -> str:
    return f"<{name}>{escape(value)}</{name}>" if value else ""


def _details(errors: tuple[tuple[str, str, str], ...]) -> str:
    return "".join(f"<ErrorDetail>{_tag('ErrorCode', code)}{_tag('Field', place)}<Message>{escape(told)}</Message>"
                   "</ErrorDetail>" for code, place, told in errors)


class ErechnungAtService(Service):
    """Il servizio web 2.0, e le sue chiamate di ritorno."""

    shape = "hub"
    operations: ClassVar[tuple[str, ...]] = ("any", "send", "access")

    def route(self, request: SimRequest) -> str | None:
        """Un indirizzo solo, senza la barra in fondo. Con ``test="true"`` il portale controlla e basta."""
        if request.method != "POST" or not request.path.endswith("/V2"):
            return None
        settings = child(soap.read_payload(request.body, request.header("Content-Type")), "Settings")
        return "access" if settings is not None and settings.get("test") in ("true", "1") else "send"

    def authorized(self, request: SimRequest) -> bool:
        """L'utente e la password della busta, senza spazi intorno. Un ``Authorization`` in più non è ammesso."""
        token = child(_header(request.body), "Security", "UsernameToken")
        given = {local_name(one): one.text or "" for one in token} if token is not None else {}
        return not request.header("Authorization") and all(
            value == value.strip() and self.accepts(name, value)
            for name, value in (("username", given.get("Username", "")), ("password", given.get("Password", ""))))

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        """Chi non è ammesso è mandato altrove: 302, come scrive la pagina. Dove, non lo dice."""
        if status in (401, 403):
            return SimResponse(302, {"Location": "/"})
        return text_response(f"<html><body><h1>{status}</h1>{escape(message)}</body></html>", status)

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if request.header("Content-Type").partition(";")[0].strip().lower() != "text/xml":
            return self.error(415, "Content-Type: text/xml")
        wrong = _malformed(request)
        return self.error(500, wrong) if wrong else super().respond(request, operation, plan)

    def account(self, request: SimRequest) -> SimResponse:
        return self.answer(request, "access", Plan())

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        asked = soap.read_payload(request.body, request.header("Content-Type"))
        if asked is None or asked.tag != f"{{{_IN}}}deliverInvoiceInvoiceInput":
            return soap.fault("Client", "deliverInvoiceInvoiceInput")
        try:
            told = f"<Success>{self._control(asked, plan, test=operation == 'access')}</Success>"
        except _Refused as refused:
            told = f"<Error>{_details(refused.errors)}</Error>"
        return soap.answer(f'<deliverInvoiceInvoiceOutput xmlns="{_IN}">{told}</deliverInvoiceInvoiceOutput>')

    # ── il controllo tecnico ──────────────────────────────────────────
    def _control(self, asked: ElementTree.Element, plan: Plan, *, test: bool) -> str:
        """Controlla la fattura e, se non è una prova, la prende. :raises _Refused: c'è un errore."""
        callback = _callback(asked)
        content = _content(child(asked, "Invoice"))
        sale = _read(content)
        _check_attachments([one for one in asked if local_name(one) == "EmbeddedAttachment"])
        name, key = self.file_name(content), "SIM-TEST"
        if test:
            submission = self.network.submit(content, filename=name, plan=plan, standard="ubl", country="AT", b2g=True)
        else:
            document = self.remember(content, name, plan, standard="ubl", country="AT", b2g=True, callback=callback)
            submission, key = document.submission, document.key
        if submission.blocking and submission.requested == "auto":
            if not test:
                document.notes["refused"] = True
            raise _Refused(*(("", one.code, one.message) for one in submission.blocking))
        order = next((one.doc_id for one in sale.references if one.kind == "order"), "")
        return (_tag("DocumentID", key) + _tag("SupplierID", sale.seller.tax_code or "")
                + _tag("SupplierEmail", sale.seller.email or "") + _tag("SupplierInvoiceNumber", sale.number)
                + _tag("OrderID", order))

    # ── l'esito ───────────────────────────────────────────────────────
    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        """La chiamata all'indirizzo dato con la fattura: una sola, quando il portale ha deciso."""
        if document.notes.get("refused") or not document.notes.get("callback"):
            return []
        decided = _decision(self.network.events(document))
        return [self._call(document, event) for event in self.network.notified(document, every_step=True)
                if decided is not None and event.key == decided.key]

    def _call(self, document: SimulatedDocument, event: MockEvent) -> Webhook:
        taken, number = event.status in (STATUS_DELIVERED, STATUS_ACCEPTED), document.number_and_date()[0]
        day = european_clock(event.at, 1).date().isoformat()
        inside = _tag("DocumentID", document.key) + _tag("SupplierInvoiceNumber", number) + _tag("InvoiceDate", day)
        if taken:
            made = event.at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            inside += (f'<PrintableInvoice mimetype="application/pdf" originalsize="{len(_PDF)}" hashalgo="SHA-256" '
                       f'hashvalue="{hashlib.sha256(_PDF).hexdigest()}" creation="{made}">'
                       f"{base64.b64encode(_PDF).decode('ascii')}</PrintableInvoice>")
        else:
            inside += _details(tuple((one.code, "", one.message) for one in document.submission.blocking)
                               or (("", "", event.message),))
        content = soap.envelope(f'<deliverInvoiceCallbackInvoiceInput xmlns="{_BACK}" version="100" '
                                f"overallsuccess={quoteattr(str(taken).lower())}>{inside}"
                                "</deliverInvoiceCallbackInvoiceInput>")
        return Webhook(provider_id=document.key, kind=event.key, at=event.at, body=content,
                       payload={"body": content, "content_type": "text/xml;charset=UTF-8"},
                       headers={"Content-Type": "text/xml;charset=UTF-8"})


def _decision(events: list[MockEvent]) -> MockEvent | None:
    """Il primo passo in cui la fattura è consegnata, o l'ultimo se la rete non dirà altro. Che cosa ne fa poi
    l'ufficio che la riceve, il portale non lo racconta."""
    taken = next((one for one in events if one.status in (STATUS_DELIVERED, STATUS_ACCEPTED)), None)
    return taken or next((one for one in events if one.final), None)


def _header(body: bytes) -> ElementTree.Element | None:
    try:
        return child(parse_untrusted(body), "Header")
    except ElementTree.ParseError:
        return None


def _malformed(request: SimRequest) -> str:
    """Perché la busta riceve un 500, secondo «Notes» ed «Error messages» della pagina. Vuoto se va bene."""
    body, start = request.body, _ENVELOPE.search(request.body)
    if not body.startswith(b"<?xml") or start is None or _header(body) is None:
        return "Serve una busta SOAP con la dichiarazione XML"
    if re.search(rb"\r(?!\n)", body):
        return "Un ritorno a capo da solo (Mac)"
    if b"\n" in start[0]:
        return "Envelope sta su più righe"
    declared = _DECLARED.match(body)
    if declared is not None and declared[1].lower() not in (b"utf-8", b"iso-8859-1"):
        return "La codifica è UTF-8 o ISO-8859-1"
    header = _header(body)
    token = child(header, "Security", "UsernameToken")
    if header is None or len(header) != 1 or token is None or [local_name(one) for one in token] != [
            "Username", "Password"]:
        return "Nell'intestazione stanno solo wsse:Security/UsernameToken/Username e Password"
    return ""


def _callback(asked: ElementTree.Element) -> str:
    """L'indirizzo a cui il portale dirà l'esito; vuoto se scriverà un'email.

    :raises _Refused: un'impostazione che fa rifiutare la fattura.
    """
    settings = child(asked, "Settings")
    if settings is None:
        return ""
    if settings.get("language", "de") not in ("de", "en"):
        raise _Refused(("", "Settings/@language", "Sind nur 'de' und 'en' möglich"))
    mails = child(settings, "EmailSettings")
    for one in () if mails is None else mails:
        if "Email" in local_name(one) and not _EMAIL.fullmatch(one.text or ""):
            raise _Refused(("", f"EmailSettings/{local_name(one)}", "Keine gültige E-Mail-Adresse"))
    callback = child(settings, "Callback")
    if callback is None or callback.get("version") != "100":
        return ""
    where = callback.get("url", "")
    try:
        return where if any(urlsplit(where).port in allowed for allowed in _PORTS) else ""
    except ValueError:
        return ""


def _content(given: ElementTree.Element | None) -> bytes:
    """I byte di un file in base64, nella codifica che dichiara. :raises _Refused: non si legge."""
    name = local_name(given) if given is not None else "Invoice"
    content = decode_base64(given.text) if given is not None else None
    if given is None or content is None:
        raise _Refused(("", name, "Kein Base64-Inhalt"))
    try:
        content.decode(codecs.lookup(given.get("encoding", "UTF-8")).name)
    except (LookupError, UnicodeDecodeError):
        raise _Refused(("", f"{name}/@encoding", "Unbekanntes oder falsches Encoding")) from None
    if not content.startswith(b"<?xml"):
        raise _Refused(("", name, "Die XML-Deklaration fehlt, oder der Inhalt beginnt mit einem BOM"))
    return content


def _read(content: bytes) -> Invoice:
    """:raises _Refused: non è una UBL che si legge."""
    try:
        if standard_of(content) == "ubl":
            return parse_invoice(content)
    except (EInvoiceError, ValueError):
        pass
    raise _Refused(("", "Invoice", "Das Format der Rechnung wird nicht unterstützt"))


def _check_attachments(attachments: list[ElementTree.Element]) -> None:
    """Un allegato sbagliato fa rifiutare la fattura intera. :raises _Refused: ce n'è uno, o sono troppi."""
    size = 0
    for one in attachments:
        name, _, extension = one.get("name", "").rpartition(".")
        content = decode_base64(one.text) or b""
        starts = _FORMATS.get(extension.lower())
        if not name or "/" in name or starts is None or not content or not content.startswith(starts):
            raise _Refused(("", "EmbeddedAttachment", "Der Typ der Beilage wird nicht unterstützt"))
        if extension.lower() == "xml" and not one.get("encoding"):
            raise _Refused(("", "EmbeddedAttachment/@encoding", "Für Text-Beilagen ist ein Encoding anzugeben"))
        size += len(content)
    if len(attachments) > _MAX_ATTACHMENTS or size > _MAX_BYTES:
        raise _Refused(("", "EmbeddedAttachment", "Maximal 200 Beilagen mit insgesamt 15 MB"))
