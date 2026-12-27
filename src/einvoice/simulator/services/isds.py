"""ISDS, le caselle dati ceche: la ricerca di una casella, l'invio, gli stati, le ricevute.

Operazioni, campi, stati, eventi e codici sono quelli dei manuali e degli XSD del regolamento del 26/6/2026
(https://datovka.gov.cz/info/cs/80.html), letti il 2026-12-26.

ISDS porta un messaggio senza guardare che cosa c'è dentro. Qui una fattura che non passa le regole EN 16931 risulta
fermata dall'antivirus (stato 3), con la regola in fondo all'evento, perché chi prova se ne accorga; quelle di Peppol
non contano. Lo stesso stato ha lo scenario ``rejected``. ``not_delivered`` è una casella chiusa dopo l'arrivo (stato
8), ``unknown_recipient`` una che non esiste, e lì il messaggio non parte. Che cosa pensi della fattura chi la riceve
non si vede: con ``accepted``, ``refused`` e ``paid`` qualcuno è entrato nella casella (stato 6) e basta.

Nostri sono l'elenco delle caselle, dove ogni IČO ne ha una, di un ente pubblico; il numero del messaggio, più lungo
di quello vero; la busta dei file ``.zfo``, che non porta una firma; i codici ``MOCK-…``, per i rifiuti di cui il
manuale non dice il codice.
"""
from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from ..._clock import european_clock, european_time
from ...errors import ValidationError
from ...formats.base import RenderedDocument
from ...mock.model import MockEvent
from ...transport.inbound import invoices_in
from ..model import SimRequest, SimResponse, decode_base64, text_response
from ..network import SimulatedDocument, SimulatedNetwork, standard_of
from ..scenarios import Fault, Plan
from . import soap
from .base import Service, Settings
from .elements import child, local_name, text
from .hub_access import _basic

__all__ = ["IsdsService"]

_NAMESPACE = "http://isds.czechpoint.cz/v20"
_INSTANCE = "http://www.w3.org/2001/XMLSchema-instance"
#: Lo spazio dei nomi dentro i file firmati, che finisce col nome del file.
_SEALED = "http://isds.czebox.cz/v20"
#: Operazione → (indirizzo, come la chiama uno scenario).
_OPERATIONS = {
    "CreateMessage": ("/DS/dz", "send"), "SignedSentMessageDownload": ("/DS/dz", "original"),
    "DummyOperation": ("/DS/dz", "access"), "GetDeliveryInfo": ("/DS/dx", "status"),
    "GetSignedDeliveryInfo": ("/DS/dx", "receipt"), "GetListOfSentMessages": ("/DS/dx", "lookup"),
    "GetMessageStateChanges": ("/DS/dx", "changes"), "ISDSSearch3": ("/DS/df", "recipient")}
#: La busta di un messaggio: l'ordine è quello di ``gMessageEnvelopeSub``.
_ENVELOPE = [
    "dmSenderOrgUnit", "dmSenderOrgUnitNum", "dbIDRecipient", "dmRecipientOrgUnit", "dmRecipientOrgUnitNum",
    "dmToHands", "dmAnnotation", "dmRecipientRefNumber", "dmSenderRefNumber", "dmRecipientIdent", "dmSenderIdent",
    "dmLegalTitleLaw", "dmLegalTitleYear", "dmLegalTitleSect", "dmLegalTitlePar", "dmLegalTitlePoint",
    "dmPersonalDelivery", "dmAllowSubstDelivery"]
_LENGTHS = {"dmAnnotation": 255, "dmToHands": 30, "dmRecipientRefNumber": 50, "dmSenderRefNumber": 50}
_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"
#: Estensione → (tipi ammessi, come comincia il contenuto).
_FORMATS = {"xml": (("application/xml", "text/xml"), b"<"), "pdf": (("application/pdf",), b"%PDF")}
_MAX_FILES, _MAX_BYTES, _MAX_PAGE = 100, 20 * 1024 * 1024, 100
_DONE = ("0000", "Provedeno úspěšně.")
_EVENTS = {
    "EV0": "Datová zpráva byla podána.",
    "EV5": "Datová zpráva byla dodána do datové schránky příjemce. Je-li příjemcem datové zprávy orgán veřejné moci "
           "vystupující v postavení orgánu veřejné moci, byla datová zpráva tímto okamžikem doručena.",
    "EV12": "Přihlásila se pověřená osoba s právem číst tuto zprávu, zpráva byla doručena přihlášením.",
    "EV3": "Datová schránka adresáta byla zpětně (tj. po dodání zprávy), znepřístupněna, datová zpráva není "
           "doručitelná (§ 11, odst. 1-4, zákona č. 300/2008 Sb.)",
    "EV8": "V příloze zprávy byla antivirovou kontrolou odhalena hrozba. Zpráva nebyla dodána."}


class _Refused(Exception):
    """Un no di ISDS: il codice e il testo."""

    def __init__(self, code: str, told: str) -> None:
        super().__init__(code)
        self.code, self.told = code, told


@dataclass
class _Story:
    """Che cosa è successo a un messaggio, finora."""

    state: str = "2"
    #: Quando, quale evento, e il suo testo.
    events: list[tuple[datetime, str]] = field(default_factory=list)
    #: I passaggi che elenca ``GetMessageStateChanges``: quello allo stato 3 non c'è.
    changes: list[tuple[datetime, str]] = field(default_factory=list)
    delivered_at: datetime | None = None
    accepted_at: datetime | None = None

    def tells(self, at: datetime, event: str, why: str = "") -> None:
        self.events.append((at, f"{event}: {_EVENTS[event]}{why}"))

    def moves(self, state: str, at: datetime, event: str) -> None:
        self.state = state
        self.tells(at, event)
        self.changes.append((at, state))


def _story(passed: list[MockEvent]) -> _Story:
    story = _Story()
    story.tells(passed[0].at, "EV0")
    for one in passed:
        if one.key in ("MLR-RE", "ERR"):  # l'ora di EV8 è quella dell'invio
            story.state = "3"
            story.tells(passed[0].at, "EV8", f" (simulazione: {one.message})")
        elif one.key in ("AS4", "FAIL"):
            story.delivered_at = one.at
            story.moves("4", one.at, "EV5")
            if one.key == "FAIL":
                story.moves("8", one.at, "EV3")
        elif one.key.startswith("IMR") and story.accepted_at is None:
            story.accepted_at = one.at
            story.moves("6", one.at, "EV12")
    return story


def _tag(name: str, value: str | None) -> str:
    return f"<{name}>{escape(value)}</{name}>" if value else f'<{name} xsi:nil="true"/>'


def _at(moment: datetime | None) -> str | None:
    """Un istante con l'ora di Praga e il suo fuso, come nelle risposte di ISDS."""
    return european_clock(moment, 1).isoformat(timespec="milliseconds") if moment else None


class IsdsService(Service):
    """I servizi web dei messaggi e delle caselle."""

    shape = "hub"
    operations: ClassVar[tuple[str, ...]] = ("any", *(word for _, word in _OPERATIONS.values()))

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._own = _box("odesílatel")

    def route(self, request: SimRequest) -> str | None:
        """L'operazione la dice il corpo, all'indirizzo che le spetta."""
        asked = soap.read_payload(request.body, request.header("Content-Type"))
        if request.method != "POST":
            return None
        if asked is None:
            return "send" if request.path.endswith("/DS/dz") else None
        place, word = _OPERATIONS.get(local_name(asked), ("", None))
        return word if request.path.endswith(place) else None

    def authorized(self, request: SimRequest) -> bool:
        user, password = _basic(request) or ("", "")
        return self.accepts("username", user) and self.accepts("password", password)

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        told = ("Authentication required! This server could not verify that you are authorized to access the URL. You "
                "either supplied the wrong credentials (e.g., bad password), or your browser doesn't understand how to "
                "supply the credentials required. Error 401") if status == 401 else message
        return text_response(f"<html><body><h1>{status}</h1>{escape(told)}</body></html>", status)

    @staticmethod
    def _told(name: str, code: str, told: str, inside: str = "") -> SimResponse:
        kind = "db" if name == "ISDSSearch3" else "dm"
        return soap.answer(
            f'<{name}Response xmlns="{_NAMESPACE}" xmlns:xsi="{_INSTANCE}">{inside}<{kind}Status><{kind}StatusCode>'
            f"{code}</{kind}StatusCode><{kind}StatusMessage>{escape(told)}</{kind}StatusMessage></{kind}Status>"
            f"</{name}Response>")

    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        if fault.name == "forbidden":
            name = next(name for name, (_, word) in _OPERATIONS.items() if word == operation)
            return self._told(name, "1004", "Nemáte právo provést tuto akci")
        return super().refuse(fault, operation)

    def account(self, request: SimRequest) -> SimResponse:
        return self.answer(request, "access", Plan())

    def search(self, request: SimRequest) -> SimResponse:
        return self.answer(request, "lookup", Plan())

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        asked = soap.read_payload(request.body, request.header("Content-Type"))
        if asked is None or not asked.tag.startswith(f"{{{_NAMESPACE}}}") or request.header("SOAPAction") != '""':
            return soap.fault("Client", "Neplatný požadavek")
        name = local_name(asked)
        try:
            if operation == "send":
                inside = f"<dmID>{self._create(asked, plan)}</dmID>"
            elif operation == "recipient":
                inside = _boxes_found(asked)
            elif operation == "lookup":
                inside = self._sent(asked)
            elif operation == "changes":
                inside = self._changes(asked)
            elif operation == "access":
                inside = ""
            else:
                inside = self._about(self._message(text(asked, "dmID")), operation)
        except _Refused as refused:
            return self._told(name, refused.code, refused.told)
        return self._told(name, *_DONE, inside)

    # ── l'invio ───────────────────────────────────────────────────────
    def _create(self, asked: ElementTree.Element, plan: Plan) -> str:
        """Prende un messaggio e ne dà il numero. :raises _Refused: non è come lo vuole ISDS, e non resta traccia."""
        envelope, files = child(asked, "dmEnvelope"), child(asked, "dmFiles")
        if envelope is None or files is None or [local_name(one) for one in envelope] != _ENVELOPE:
            raise _Refused("MOCK-ENVELOPE", "dmEnvelope: chybí povinný element, nebo je v jiném pořadí")
        given = {local_name(one): (one.text or "").strip() for one in envelope}
        if not _is_box(given["dbIDRecipient"]):
            raise _Refused("MOCK-BOX-ID", "Neplatné ID datové schránky")
        for name, longest in _LENGTHS.items():
            if len(given[name]) > longest:
                raise _Refused("MOCK-LENGTH", f"{name}: maximální délka je {longest} znaků")
        content, called = _attachments(files)
        try:
            sale = invoices_in(content, called)[0][1]
        except ValidationError:
            sale = content
        document = self._hand_over(sale, called, plan, envelope=given, size=len(content))
        if "unknown_recipient" in (document.submission.scenario, document.submission.requested):
            document.notes["refused"] = True
            raise _Refused("MOCK-BOX", "Datová schránka příjemce neexistuje, nebo je znepřístupněna")
        return document.key

    def _hand_over(self, sale: bytes, called: str, plan: Plan, **notes: Any) -> SimulatedDocument:
        """Dà la fattura alla rete, che ne controlla le regole EN 16931. Quelle di Peppol qui non valgono: vogliono un
        indirizzo elettronico, che un comune senza partita IVA non ha e in una casella dati non serve."""
        network, standard = self.network.environment, standard_of(sale)
        broken = network.check(RenderedDocument(standard, sale, "application/xml", called), country="CZ", b2g=True)
        enforced = network.enforce_rules
        network.enforce_rules = enforced and any(one.blocking and one.rule_set != "peppol" for one in broken)
        try:
            return self.remember(sale, called, plan, standard=standard, country="CZ", b2g=True, **notes)
        finally:
            network.enforce_rules = enforced

    # ── ciò che ISDS racconta di un messaggio ─────────────────────────
    def _message(self, key: str) -> SimulatedDocument:
        found = self.find(key)
        if found is None or found.notes.get("refused"):
            raise _Refused("1219", f"Zpráva {key} pro ({self._own}) není v databázi")
        return found

    def _envelope(self, document: SimulatedDocument) -> str:
        """La busta con ciò che ISDS ci aggiunge: chi manda e il numero."""
        given = document.notes.get("envelope") or {}
        known = {"dmID": document.key, "dbIDSender": self._own, "dmSender": "Odesílatel",
                 "dmSenderAddress": "Praha, CZ", "dmSenderType": "20", "dmRecipient": "Příjemce",
                 "dmRecipientAddress": "Praha, CZ"}
        return "".join(_tag(name, value) for name, value in known.items()) + "".join(
            _tag(name, given.get(name)) for name in _ENVELOPE)

    def _about(self, document: SimulatedDocument, operation: str) -> str:
        """Lo stato, la ricevuta firmata o il messaggio firmato."""
        story = _story((self.network.read if operation == "status" else self.network.events)(document))
        if operation == "original":
            if story.state == "2":
                raise _Refused("1229", "Zpráva nebyla dosud dodána do schránky příjemce")
            if story.state == "3":
                raise _Refused("MOCK-STOPPED", "Zprávu, která neprošla antivirovou kontrolou, nelze stáhnout")
            main = base64.b64encode(document.content).decode("ascii")
            return _sealed("SentMessage", "MessageDownloadResponse", (
                f"<dmReturnedMessage><dmDm>{self._envelope(document)}<dmFiles><dmFile dmMimeType=\"application/xml\" "
                f'dmFileMetaType="main" dmFileDescr="faktura.xml"><dmEncodedContent>{main}</dmEncodedContent></dmFile>'
                "</dmFiles></dmDm></dmReturnedMessage>"))
        digest = base64.b64encode(hashlib.sha256(document.content).digest()).decode("ascii")
        events = "".join(f"<dmEvent>{_tag('dmEventTime', _at(at))}{_tag('dmEventDescr', described)}</dmEvent>"
                         for at, described in story.events)
        told = (f'<dmDelivery><dmDm>{self._envelope(document)}</dmDm><dmHash algorithm="SHA-256">{digest}</dmHash>'
                f"<dmQTimestamp>MAA=</dmQTimestamp>{_tag('dmDeliveryTime', _at(story.delivered_at))}"
                f"{_tag('dmAcceptanceTime', _at(story.accepted_at))}{_tag('dmMessageStatus', story.state)}"
                f"<dmEvents>{events}</dmEvents></dmDelivery>")
        return told if operation == "status" else _sealed("delivery", "GetDeliveryInfoResponse", told)

    # ── gli elenchi ───────────────────────────────────────────────────
    def _known(self) -> list[tuple[SimulatedDocument, _Story]]:
        """I messaggi presi, dal più recente."""
        return [(document, _story(self.network.events(document)))
                for document in reversed(self.network.documents.values()) if not document.notes.get("refused")]

    def _sent(self, asked: ElementTree.Element) -> str:
        """I messaggi mandati, dall'ultimo consegnato. Quelli ancora in lavorazione (stati 1 e 2) non ci sono."""
        within, wanted = _interval(asked), int(text(asked, "dmStatusFilter"))
        first, most = int(text(asked, "dmOffset") or 1), int(text(asked, "dmLimit") or 1000)
        found = []
        for document, story in self._known():
            at = story.delivered_at or (story.events[0][0] if story.state == "3" else None)
            if at and within[0] <= at <= within[1] and (wanted == -1 or wanted & 1 << int(story.state)):
                found.append((at, document, story))
        found.sort(key=lambda one: one[0], reverse=True)
        return "<dmRecords>" + "".join(
            f"<dmRecord><dmOrdinal>{place}</dmOrdinal>{self._envelope(document)}"
            f"<dmMessageStatus>{story.state}</dmMessageStatus>"
            f"<dmAttachmentSize>{-(-int(document.notes['size']) // 1024)}</dmAttachmentSize>"
            f"{_tag('dmDeliveryTime', _at(story.delivered_at))}{_tag('dmAcceptanceTime', _at(story.accepted_at))}"
            "</dmRecord>" for place, (_, document, story) in enumerate(found, start=1)
            if first <= place < first + most) + "</dmRecords>"

    def _changes(self, asked: ElementTree.Element) -> str:
        """Ogni cambiamento di stato nell'intervallo, dal primo: un messaggio può comparire più volte."""
        within = _interval(asked)
        found = sorted((at, document.key, state) for document, story in self._known()
                       for at, state in story.changes if within[0] <= at <= within[1])
        return "<dmRecords>" + "".join(
            f"<dmRecord><dmID>{key}</dmID><dmEventTime>{_at(at)}</dmEventTime>"
            f"<dmMessageStatus>{state}</dmMessageStatus></dmRecord>" for at, key, state in found) + "</dmRecords>"


# ── le caselle ─────────────────────────────────────────────────────────────


def _check(six: str) -> str:
    """Il settimo carattere di una casella, che controlla gli altri (manuale dei messaggi, §1.3.4.1)."""
    total = 0
    for position, one in enumerate(six):
        code = _ALPHABET.index(one) * (2 if position % 2 else 1)
        total += code // 32 + code % 32
    rest = total % 32
    return _ALPHABET[32 - rest if rest else 0]


def _is_box(value: str) -> bool:
    return re.fullmatch(f"[{_ALPHABET}]{{7}}", value) is not None and _check(value[:6]) == value[6]


def _box(whose: str) -> str:
    """La casella di un soggetto: per lo stesso è sempre la stessa."""
    six = "".join(_ALPHABET[one % 32] for one in hashlib.sha256(whose.encode()).digest()[:6])
    return six + _check(six)


def _boxes_found(asked: ElementTree.Element) -> str:
    """``ISDSSearch3``: chi cerca un IČO trova una casella. Le altre ricerche qui non trovano niente."""
    wanted, kind = "".join(text(asked, "searchText").split()), text(asked, "searchType")
    if not wanted:
        raise _Refused("1152", "Nezadaná vyhledávací fráze")
    if kind == "ICO" and re.fullmatch(r"[0-9]{1,8}", wanted) is None:
        raise _Refused("1154", "Neplatné IČO")
    if int(text(asked, "pageSize") or 50) > _MAX_PAGE:
        raise _Refused("1156", "Příliš velká hodnota pageSize")
    count, found = 0, ""
    if kind == "ICO" and int(text(asked, "page") or 0) == 0:
        subject, count = wanted.zfill(8), 1
        found = "<dbResult>" + "".join(_tag(name, value) for name, value in (
            ("dbID", _box(subject)), ("dbType", "OVM"), ("dbName", "Úřad (simulace)"), ("dbAddress", "Praha, CZ"),
            ("dbBiDate", None), ("dbICO", subject), ("dbIdOVM", subject), ("dbSendOptions", "DZ"))) + "</dbResult>"
    return (f"<totalCount>{count}</totalCount><currentCount>{count}</currentCount><position>0</position>"
            f"<lastPage>true</lastPage><dbResults>{found}</dbResults>")


# ── i file ─────────────────────────────────────────────────────────────────


def _attachments(files: ElementTree.Element) -> tuple[bytes, str]:
    """La fattura e il suo nome, il primo dei file. :raises _Refused: uno dei file non è come lo vuole ISDS."""
    read = [_attachment(one) for one in files]
    if not 0 < len(read) <= _MAX_FILES or files[0].get("dmFileMetaType") != "main":
        raise _Refused("MOCK-FILES", "Zpráva musí mít 1 až 100 písemností, první je typu main")
    if sum(len(content) for content, _ in read) > _MAX_BYTES:
        raise _Refused("MOCK-SIZE", "Velikost písemností přesahuje 20 MB")
    return read[0]


def _attachment(one: ElementTree.Element) -> tuple[bytes, str]:
    called, mime = one.get("dmFileDescr", ""), one.get("dmMimeType", "")
    content = decode_base64(text(one, "dmEncodedContent")) or b""
    allowed, start = _FORMATS.get(called.rpartition(".")[2].lower(), ((), b"\0"))
    if len(called) > 255 or mime not in allowed or not content.lstrip().startswith(start):
        raise _Refused("1214", "Obsah souboru nebyl identifikován")
    return content, called


def _interval(asked: ElementTree.Element) -> tuple[datetime, datetime]:
    """``dmFromTime`` e ``dmToTime``: un'ora senza fuso è quella di Praga, una che manca non è un limite."""
    ends: Mapping[str, datetime] = {
        name: european_time(datetime.fromisoformat(given), 1)
        for name in ("dmFromTime", "dmToTime") if (given := text(asked, name))}
    return (ends.get("dmFromTime", european_time(datetime(2009, 1, 1), 1)),
            ends.get("dmToTime", european_time(datetime(9998, 1, 1), 1)))


def _der(tag: int, *parts: bytes) -> bytes:
    inside = b"".join(parts)
    size = len(inside).to_bytes((len(inside).bit_length() + 7) // 8, "big")
    return bytes([tag]) + (bytes([len(inside)]) if len(inside) < 128 else bytes([0x80 | len(size)]) + size) + inside


def _sealed(place: str, root: str, inside: str) -> str:
    """``dmSignature``: una busta CMS come quella di ISDS, con lo spazio dei nomi che usa lì, e senza la firma."""
    content = (f'<?xml version="1.0" encoding="UTF-8"?><{root} xmlns="{_SEALED}/{place}" xmlns:xsi="{_INSTANCE}">'
               f"{inside}</{root}>").encode()
    signed, plain = bytes.fromhex("06092a864886f70d010702"), bytes.fromhex("06092a864886f70d010701")
    envelope = _der(0x30, signed, _der(0xA0, _der(
        0x30, b"\x02\x01\x01", _der(0x31), _der(0x30, plain, _der(0xA0, _der(0x04, content))), _der(0x31))))
    return f"<dmSignature>{base64.b64encode(envelope).decode('ascii')}</dmSignature>"
