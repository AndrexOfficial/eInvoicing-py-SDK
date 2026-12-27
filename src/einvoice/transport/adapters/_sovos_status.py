"""Le notifiche di Sovos: che cosa dicono di un documento, e quale conta.

Le tabelle stanno sotto https://docs.sovos.com/en/e-invoicing/compliance-network-implementation-guide/,
lette il 2026-12-26: ``response-handling/sovos-application-responses-and-status-codes`` per tutti, poi
``germany/send-invoices``, ``france/france-application-response-and-status-codes`` e, per l'Italia,
``send-invoices``, ``lifecycles-and-use-cases`` e ``italy-specific-codes``.

* Lo stesso codice di Sovos cambia significato col paese: il 203 è «Approuvée» in Francia, e in Italia può
  accompagnare una consegna, un'attestazione o la decorrenza dei termini. La parola che si legge qui porta
  il paese (``FR-203``), e in Italia il nome della notifica di SdI (``IT-RicevutaConsegna``).
* Il 209 chiude un giro di lavoro, e non dice com'è andata: arriva anche dopo uno scarto.
* Le notifiche possono arrivare fuori ordine. Contano la loro data e il peso dell'esito: un errore di rete
  non cancella una consegna, e un rifiuto resta.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, NamedTuple

from ..._xml import read_root
from ...enums import NotificationType
from ...errors import ValidationError
from .._fields import identifier, read_path
from .._hub_inbound import document_bytes, moment
from ..base import STATUS_ACCEPTED, STATUS_DELIVERED, STATUS_NOT_DELIVERED, STATUS_REJECTED

__all__ = ["Attachment", "Notice", "Response", "deciding", "kind_of", "notice_of", "read_response", "without_content"]

_CLOUD = "SCICloudStatusCode"
#: Dove una risposta mette i motivi. Il secondo nome è di un esempio francese.
_REASONS = frozenset({"SCIGovtStatusCode", "SCIGovStatusCode", "SCIInternalValidationStatusCode",
                      "SCIInternalValidation", "SCIMarketValidation", "SCIERPStatusCode"})
#: Il giro di lavoro finito e i passi che non parlano dell'esito: stampa, PDF, archivio.
_SILENT = frozenset({"205", "207", "208", "209"})
#: Il codice con cui una fattura in arrivo è pronta da scaricare.
_READY = {"DE": "215", "FR": "215", "IT": "209"}
_PROCESSING = frozenset({"100", "101", "102", "103", "104", "105", "106"})

_OUTCOME, _DEADLINE = "NotificaEsito", "NotificaDecorrenzaTermini"
_SDI_NOTICES = ("NotificaScarto", _OUTCOME, _DEADLINE, "RicevutaConsegna", "NotificaMancataConsegna",
                "AttestazioneTrasmissioneFattura")
#: «Déposée» presso il fisco, e la piattaforma di chi compra non l'ha ricevuta.
_NOT_SENT = "NON_TRANSMISE"
#: Il 400 con uno di questi rifiuta i dati per il fisco (Flow 1): la fattura l'ha avuta chi compra.
_TAX_REFUSALS = frozenset({"REJ_SEMAN", "REJ_UNI", "REJ_COH"})
#: I passi della copia per il fisco: vanno per conto loro.
_TAX_STEPS = frozenset({"104", "200", "229"})
#: I «no» che dice chi compra.
_BUYER_REFUSALS = frozenset({"FR-405", f"IT-{_OUTCOME}/RE", "IT-405"})

_WEIGHTS = {STATUS_REJECTED: 4, STATUS_ACCEPTED: 3, STATUS_DELIVERED: 2}
_ANCIENT = datetime.min.replace(tzinfo=UTC)


class _Block(NamedTuple):
    """Un ``cac:Status``: di quale elenco è il codice, il codice, che cosa vuol dire, il dettaglio."""

    listed: str
    code: str
    reason: str
    text: str


@dataclass(frozen=True)
class Attachment:
    """Un file di una risposta: dentro di lei, o a un indirizzo."""

    #: Tutto ciò che la risposta dice di lui (tipo, formato, nome), in minuscolo.
    label: str
    link: str = ""
    content: bytes | None = field(default=None, repr=False)

    @property
    def original(self) -> bool:
        """È il documento com'è partito o com'è arrivato (``Legal``), e non una sua conversione."""
        return "legal" in self.label

    @property
    def converted(self) -> bool:
        """È il documento nel formato del gestionale."""
        return not self.original and any(word in self.label for word in ("integration", "canonical"))

    @property
    def rendering(self) -> bool:
        """È il PDF, o il documento nel formato del gestionale."""
        return self.converted or (not self.original and "pdf" in self.label)


@dataclass(frozen=True)
class Response:
    """Una ApplicationResponse, letta."""

    blocks: tuple[_Block, ...]
    code: str
    sdi_id: str | None
    attachments: tuple[Attachment, ...]


@dataclass(frozen=True)
class Notice:
    """Una notifica, letta con le regole del suo paese."""

    at: datetime | None
    code: str
    #: Che cosa dice, col paese davanti. Vuota se non parla dell'esito.
    word: str
    message: str | None
    sdi_id: str | None
    #: Riguarda solo i dati mandati al fisco (Francia).
    tax_only: bool
    #: Fra quelle in arrivo: porta una fattura da scaricare.
    ready: bool
    raw: dict[str, Any] = field(repr=False)
    response: Response | None = field(default=None, repr=False)
    #: I byte della risposta, com'è arrivata.
    content: bytes | None = field(default=None, repr=False)

    @property
    def proof(self) -> bool:
        """Da conservare: un passo che conta, e non «lo sto lavorando»."""
        return bool(self.word) and (self.code not in _PROCESSING or self.word.startswith("FR-102"))


# ── leggere ────────────────────────────────────────────────────────────


def read_response(content: bytes | None) -> Response | None:
    """La ApplicationResponse, o ``None`` se il contenuto è altro: in Francia può essere la fattura."""
    if not content:
        return None
    try:
        root = read_root(content)
    except ValidationError:
        return None
    if not root.tag.endswith("}ApplicationResponse"):
        return None
    return Response(
        blocks=tuple(_blocks(root)), code=_text(root.find(".//{*}Response/{*}ResponseCode")),
        sdi_id=next((identifier(_text(one)) for one in root.iterfind(".//{*}HeaderFields/{*}Field")
                     if one.get("name") == "SdiId"), None),
        attachments=tuple(_attachments(root)))


def _blocks(root: ET.Element) -> Iterator[_Block]:
    for status in root.iterfind(".//{*}Response/{*}Status"):
        code = status.find("{*}StatusReasonCode")
        if code is not None:
            yield _Block(code.get("listID") or "", _text(code), _text(status.find("{*}StatusReason")),
                         _text(status.find("{*}Text")))


def _attachments(root: ET.Element) -> Iterator[Attachment]:
    for reference in root.iterfind(".//{*}DocumentResponse/{*}DocumentReference"):
        uri = reference.find("{*}Attachment/{*}ExternalReference/{*}URI")
        embedded = reference.find("{*}Attachment/{*}EmbeddedDocumentBinaryObject")
        told = [value for one in reference.iter() for value in one.attrib.values()]
        told += [_text(one) for one in reference.iter() if one is not uri and one is not embedded]
        link, content = _text(uri), document_bytes(_text(embedded))
        if link or content:
            yield Attachment(" ".join(filter(None, told)).lower(), link, content)


def _text(element: ET.Element | None) -> str:
    return (element.text or "").strip() if element is not None else ""


def notice_of(raw: dict[str, Any], country: str, content: bytes | None = None) -> Notice:
    """La notifica letta: dai suoi metadati e, dove c'è, dalla risposta che porta in ``content``."""
    given = content or document_bytes(raw.get("content"))
    response = read_response(given)
    blocks = response.blocks if response else ()
    authority = _metadata(raw, "sciGovtStatusCode")
    code = _metadata(raw, "sciCloudStatusCode") or next(
        (one.code for one in reversed(blocks) if one.listed == _CLOUD), "")
    marks = {one.code for one in blocks} | {authority}
    refused = (_metadata(raw, "sciResponseCode") or (response.code if response else "")) == "RE"
    tax_refusal = country == "FR" and code == "400" and bool(marks & _TAX_REFUSALS)
    return Notice(
        at=moment(raw.get("createdDate")), code=code,
        word=_word(country, code, marks, refused=refused, tax_refusal=tax_refusal),
        message=_reasons(blocks) or identifier(_metadata(raw, "sciGovtStatusMessage")),
        sdi_id=(response.sdi_id if response else None) or identifier(_metadata(raw, "SdiId")),
        tax_only=tax_refusal or (country == "FR" and code in _TAX_STEPS),
        ready=code == _READY.get(country) and not refused,
        raw=without_content(raw), response=response, content=given if response else None)


def _metadata(raw: dict[str, Any], name: str) -> str:
    return str(read_path(raw, f"metadata.{name}") or "").strip()


def without_content(raw: dict[str, Any]) -> dict[str, Any]:
    """La notifica senza il documento che porta."""
    return {name: value for name, value in raw.items() if name != "content"}


def _word(country: str, code: str, marks: set[str], *, refused: bool, tax_refusal: bool) -> str:
    if country == "IT":
        notice = next((name for name in _SDI_NOTICES if name in marks), "")
        if notice:
            answer = f"/{'RE' if refused or code == '405' else 'AP'}" if notice == _OUTCOME else ""
            return f"IT-{notice}{answer}"
    if not code or code in _SILENT:
        return ""
    if country == "FR" and code == "102" and _NOT_SENT in marks:
        return f"FR-102/{_NOT_SENT}"
    return f"{country}-{code}" + ("/REJ" if tax_refusal else "")


def _reasons(blocks: Iterable[_Block]) -> str | None:
    """I motivi, «[00404] Fattura duplicata». Senza, che cosa vuol dire il codice di Sovos."""
    told = [f"[{one.code}] {one.reason}" + (f" ({one.text})" if one.text else "")
            for one in blocks if one.listed in _REASONS and one.code not in _SDI_NOTICES]
    said = told or [one.reason for one in blocks if one.listed == _CLOUD and one.reason]
    return "; ".join(dict.fromkeys(said)) or None


# ── scegliere ──────────────────────────────────────────────────────────


def deciding(notices: Iterable[Notice], normalize: Callable[[str], str | None]) -> Notice | None:
    """La notifica che dice com'è andata, o ``None`` se nessuna parla dell'esito.

    Un rifiuto conta più di un'approvazione, e questa più di una consegna; per il resto vale l'ultima. In
    Francia approvazione e contestazione sono parole di chi compra, e vale l'ultima delle due. Il messaggio
    dice anche se il fisco ha respinto la sua copia dei dati.
    """
    ordered = sorted((one for one in notices if one.word), key=lambda one: one.at or _ANCIENT)
    if not ordered:
        return None
    last = max(range(len(ordered)), key=lambda place: (_weight(ordered[place], normalize), place))
    chosen = ordered[last]
    aside = [one.message for one in ordered if one.word == "FR-400/REJ" and one is not chosen and one.message]
    if not aside:
        return chosen
    told = "; ".join(filter(None, (chosen.message, f"il fisco ha respinto i dati della fattura: {aside[-1]}")))
    return replace(chosen, message=told)


def _weight(notice: Notice, normalize: Callable[[str], str | None]) -> int:
    status = normalize(notice.word)
    if status is None or notice.tax_only:
        return 0
    if status == STATUS_DELIVERED and notice.word.startswith("FR-"):
        status = STATUS_ACCEPTED
    return _WEIGHTS.get(status, 1)


def kind_of(notice: Notice, status: str | None) -> tuple[NotificationType, bool] | None:
    """Che notifica è per il pacchetto, e se è positiva. ``None``: non è ancora un esito."""
    if notice.word == f"IT-{_DEADLINE}":
        return NotificationType.DEADLINE_PASSED, True
    if notice.word in _BUYER_REFUSALS:
        return NotificationType.OUTCOME, False
    known = {STATUS_ACCEPTED: (NotificationType.OUTCOME, True), STATUS_DELIVERED: (NotificationType.DELIVERED, True),
             STATUS_REJECTED: (NotificationType.REJECTED, False),
             STATUS_NOT_DELIVERED: (NotificationType.NOT_DELIVERED, True)}
    return known.get(status or "")
