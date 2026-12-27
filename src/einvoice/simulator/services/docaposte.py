"""Maileva (Docaposte): un invio in tre chiamate, il suo destinatario, ciò che arriva, le risposte.

Le forme sono quelle delle tre specifiche di https://www.maileva.com/catalogue-api/, lette il
2026-12-26: ``/invoices/v2``, ``/incoming_invoices/v1`` e ``/invoices_lifecycle/v1``.

Un invio qui porta un documento solo, come lo manda l'adattatore. L'identificativo nasce quando si
apre, e contiene lo scenario chiesto: un altro processo rilegge quello.

Sono nostri, perché la documentazione non li dice: ciò che sta negli archivi, l'XML dentro il PDF di
una fattura ricevuta, e i campi in cui cerca ``q``, che sono ``name`` e ``custom_id``.
"""
from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

from ...errors import EInvoiceError
from ...mock.model import MockEvent
from ...mock.token import MockToken, base36
from ...mock.workflows import WORKFLOWS
from ...models import Invoice
from ...parsing import parse_invoice
from ..arrivals import SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response
from ..network import SimulatedDocument, SimulatedNetwork, standard_of
from ..scenarios import Plan
from .base import Settings, keep
from .elements import fields_document
from .hub import HubService, _form_fields, _part

__all__ = ["DocaposteService"]

_Reply = Callable[[SimRequest, dict[str, str], Plan], SimResponse]

_SENDINGS, _INCOMING = "/invoices/v2/sendings", "/incoming_invoices/v1/incoming_invoices"
_MESSAGES = "/invoices_lifecycle/v1/cdar_files"
_KEY = "(?P<key>[^/]+)"
_MEGABYTE = 1024 * 1024
#: Le lunghezze di un invio.
_LENGTHS = {"name": 256, "custom_id": 36, "custom_data": 255}
_FORMATS = {"ubl": "UBL", "cii": "CII"}

#: Un passo della riforma francese → la parola di ``delivery_statuses``.
_STEPS = {"200": "DEPOSITED", "201": "SENT", "202": "RECEIVED", "203": "ACKNOWLEDGE", "204": "IN_PROCESS",
          "205": "APPROVED", "206": "CONDITIONNALY_ACCEPTED", "207": "UNDER_QUERY", "208": "ON_HOLD",
          "209": "COMPLETED", "210": "REFUSED", "211": "PAYMENT_SENT", "212": "PAID", "213": "PA_REJECTED"}
#: La parola di un passo di un'altra rete, dal suo stato.
_USUAL = {"submitted": "DEPOSITED", "pending": "SENT", "delivered": "ACKNOWLEDGE", "accepted": "APPROVED",
          "not_delivered": "HARD_BOUNCE"}
#: Dopo uno di questi il ciclo di vita è finito.
_LAST = frozenset({"PA_REJECTED", "REFUSED", "PAID"})

#: Gli stati che può creare chi compra (``BY``) e chi vende (``SE``).
_CREATED_BY = {"BY": frozenset({"ACCEPTED", "CONDITIONNALY_ACCEPTED", "REFUSED", "IN_PROCESS", "ON_HOLD",
                                "UNDER_QUERY", "PAYMENT_SENT"}),
               "SE": frozenset({"COMPLETED", "PAID"})}
_ORDERS = "CMD_ERR SIRET_ERR CODE_ROUTAGE_ERR REF_CT_ABSENT REF_ERR"
_GOODS = "PU_ERR REM_ERR QTE_ERR ART_ERR MODPAI_ERR QUALITE_ERR LIVR_INCOMP AUTRE"
_BILLING = ("TX_TVA_ERR MONTANTTOTAL_ERR CALCUL_ERR NON_CONFORME DOUBLON DEST_ERR TRANSAC_INC EMMET_INC CONTRAT_TERM "
            "DOUBLE_FACT ADR_ERR TADR_ERR")
#: I codici di ``rejection_details`` che vanno con ogni stato.
_REASONS = {word: frozenset(codes.split()) for word, codes in {
    "REFUSED": f"{_BILLING} CMD_ERR REF_CT_ABSENT", "ON_HOLD": f"JUSTIF_ABS COORD_BANC_ERR {_ORDERS}",
    "UNDER_QUERY": f"{_BILLING} {_ORDERS} {_GOODS} COORD_BANC_ERR", "CONDITIONNALY_ACCEPTED": f"{_ORDERS} {_GOODS}",
}.items()}
_AMOUNTS = frozenset({"MEN", "MPA", "RAP", "ESC", "RAB", "REM", "MAP", "MAPTTC", "MNA", "MNATTC", "CBB", "DIV", "DVA",
                      "MAJ"})
#: Le aliquote di ``tva_rate``.
_RATES = frozenset({0, 10, 13, 20, 8.5, 19.6, 2.1, 5.5, 7, 20.6, 1.05, 0.9, 1.75, 9.2, 9.6})


@dataclass
class _Draft:
    """Un invio non ancora partito."""

    plan: Plan
    about: dict[str, Any]
    #: Il documento e il nome del file.
    documents: list[tuple[bytes, str]] = field(default_factory=list)


class DocaposteService(HubService):
    """Le tre API di Maileva."""

    operations = (*HubService.operations, "open", "upload")  # type: ignore[assignment]

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._drafts: dict[str, _Draft] = {}
        #: Un messaggio di ciclo di vita e dove finisce quando parte; ``None`` se è partito.
        self._messages: dict[str, tuple[list[dict[str, Any]], dict[str, Any]] | None] = {}
        calls: tuple[tuple[str, str, str, _Reply], ...] = (
            ("POST", _SENDINGS, "open", self._open),
            ("POST", f"{_SENDINGS}/{_KEY}/documents", "upload", self._load),
            ("POST", f"{_SENDINGS}/{_KEY}/submit", "send", self._submit),
            ("GET", _SENDINGS, "access", self._sendings),
            ("GET", f"{_SENDINGS}/{_KEY}", "status", self._sending),
            ("GET", f"{_SENDINGS}/{_KEY}/recipients", "status", self._recipients),
            ("GET", f"{_SENDINGS}/{_KEY}/recipients/(?P<recipient>[^/]+)/download_archive", "evidence", self._archive),
            ("GET", _INCOMING, "inbox", self._incoming),
            ("GET", f"{_INCOMING}/{_KEY}", "inbox", self._incoming_one),
            ("GET", f"{_INCOMING}/{_KEY}/download_archive", "file", self._incoming_file),
            ("GET", f"{_MESSAGES}/{_KEY}/download_archive", "evidence", self._message_archive),
            ("POST", f"{_MESSAGES}/import_from_(?P<origin>invoice|incoming_invoice)", "respond", self._message),
            ("POST", f"{_MESSAGES}/{_KEY}/submit", "respond", self._message_sent),
        )
        self._calls = [(method, re.compile(f"{path}/?$"), operation, reply)
                       for method, path, operation, reply in calls]

    # ── le richieste ──────────────────────────────────────────────────
    def _call(self, request: SimRequest) -> tuple[str, _Reply, dict[str, str]] | None:
        """L'operazione, chi risponde e i pezzi dell'indirizzo."""
        for method, path, operation, reply in self._calls:
            found = path.search(request.path) if method == request.method else None
            if found is not None:
                return operation, reply, {name: unquote(text) for name, text in found.groupdict().items()}
        return None

    def route(self, request: SimRequest) -> str | None:
        found = self._call(request)
        if found is None:
            return self.access.operation(request)
        return "lookup" if found[0] == "access" and "q" in request.query else found[0]

    def begins(self, request: SimRequest, operation: str) -> bool:
        return operation == "open"

    def error(self, status: int, message: str, *, operation: str = "", code: str = "") -> SimResponse:
        super().error(status, message, operation=operation)  # un 401 ricorda che il token è scaduto
        told = {"code": code or f"SIMULATOR_{status}", "message": message}
        return json_response({"errors": [told]} if status == 400 or operation in self.open_operations else told, status)

    def _no(self, code: str, message: str) -> SimResponse:
        return self.error(400, message, code=code)

    def _missing(self) -> SimResponse:
        return self.error(404, "La ressource n'existe pas", code="RESOURCE_NOT_FOUND")

    def account(self, request: SimRequest) -> SimResponse:
        return self._sendings(request, {}, Plan())

    def search(self, request: SimRequest) -> SimResponse:
        return self._sendings(request, {}, Plan())

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        found = self._call(request)
        if found is not None:
            return found[1](request, found[2], plan)
        told = self.access.sign_in(request)
        return told if told.status == 200 else self.error(
            told.status, str(told.json().get("error_description")), operation=operation)

    # ── un invio ──────────────────────────────────────────────────────
    def _open(self, request: SimRequest, _given: Mapping[str, str], plan: Plan) -> SimResponse:
        about = request.json_object()
        if not about.get("name"):
            return self._no("ATTRIBUTE_MANDATORY", "name: manca")
        wrong = _too_long(about, _LENGTHS)
        if wrong:
            return self._no("ATTRIBUTE_TOO_LONG", wrong)
        key = self._new_key(plan)
        draft = keep(self._drafts, key, _Draft(plan, {
            name: about[name] for name in ("name", "custom_id") if about.get(name)}))
        return json_response(_summary(key, draft.about, "DRAFT"), 201).with_headers(Location=f"/sendings/{key}")

    def _new_key(self, plan: Plan) -> str:
        """Un identificativo che porta lo scenario: nasce prima che si sappia che documento è."""
        network, ids = WORKFLOWS["fr.pdp"], self.network.ids
        return TEXT_MARK + MockToken(
            network.key, network.resolve(plan.outcome.partition(":")[0]), self.network.now(), plan.step,
            base36(ids.draw() % 36 ** 7)).encode()

    def _not_a_draft(self, key: str) -> SimResponse:
        if self.find(key) is None:
            return self._missing()
        return self._no("SENDING_STATUS_NOT_DRAFT", "L'invio è già partito")

    def _load(self, request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        draft = self._drafts.get(given["key"])
        if draft is None:
            return self._not_a_draft(given["key"])
        about, (content, filename) = _form_fields(request).get("metadata"), _part(request, "document")
        if not isinstance(about, dict) or not about.get("name") or not content:
            return self._no("ATTRIBUTE_MANDATORY", "servono document e metadata, col suo name")
        wrong = _too_long(about, {"name": 80})
        if wrong:
            return self._no("ATTRIBUTE_TOO_LONG", wrong)
        if len(content) > 4 * _MEGABYTE:
            return self._no("DOCUMENT_MAX_SIZE_EXCEEDED", "Il documento supera i 4 MB")
        kind = "FACTUR-X" if content.startswith(b"%PDF") else _FORMATS.get(standard_of(content))
        if kind is None:
            return self._no("DOCUMENT_FORMAT_NOT_ACCEPTED", "Si accettano UBL, CII e Factur-X")
        if draft.documents:
            return self._no("SIMULATOR_ONE_DOCUMENT", "Il simulatore tiene un documento per invio")
        draft.documents.append((content, filename or str(about["name"])))
        return json_response({"id": f"{given['key']}-D1", "name": about["name"], "document_format": kind,
                              "size": len(content), "creation_date": _instant(self.network.now())}, 201)

    def _submit(self, _request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        key = given["key"]
        draft = self._drafts.get(key)
        if draft is None:
            return self._not_a_draft(key)
        if not draft.documents:
            return self._no("NO_DOCUMENT_IN_SENDING", "L'invio non ha documenti")
        content, filename = draft.documents[0]
        self.network.remember(key, self.network.submit(content, filename=filename, plan=draft.plan), draft.plan,
                              **draft.about)
        del self._drafts[key]
        return SimResponse(202)

    def _sendings(self, request: SimRequest, _given: Mapping[str, str], _plan: Plan) -> SimResponse:
        """Gli invii, tutti o quelli in cui si trova ``q``."""
        asked, entries = request.query.get("q", ""), []
        known = [(key, draft.about, "DRAFT") for key, draft in self._drafts.items()]
        known += [(document.key, document.notes, "PROCESSED") for document in self.network.documents.values()]
        for key, about, status in known:
            if any(asked in str(about.get(name)) for name in ("name", "custom_id")):
                entries.append(_summary(key, about, status))
        return self._page(request, entries, "sendings")

    def _page(self, request: SimRequest, entries: list[dict[str, Any]], where: str) -> SimResponse:
        first, size = request.query.get("start_index", "1"), request.query.get("count", "50")
        if not first.isdigit() or int(first) < 1 or not size.isdigit() or not 1 <= int(size) <= 500:
            return self._no("INVALID_ATTRIBUTE", "start_index parte da 1, count va da 1 a 500")
        page = entries[int(first) - 1:int(first) - 1 + int(size)]
        return json_response({where: page, "paging": {"total_results": len(entries)}})

    # ── lo stato e gli archivi ────────────────────────────────────────
    def _sending(self, _request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        key = given["key"]
        if key in self._drafts:
            return json_response(_summary(key, self._drafts[key].about, "DRAFT"))
        document = self.find(key)
        if document is None:
            return self._missing()
        waiting = self.network.read(document)[-1].key == "PEND"
        return json_response(_summary(key, document.notes, "ACCEPTED" if waiting else "PROCESSED"))

    def _recipients(self, request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        document = self.find(given["key"])
        if document is None:
            return self._page(request, [], "recipients") if given["key"] in self._drafts else self._missing()
        key, archive = f"{document.key}-R1", {}
        if document.content:
            archive = {"archive_date": _instant(document.submission.submitted_at),
                       "archive_url": f"/sendings/{document.key}/recipients/{key}/download_archive"}
        return self._page(request, [{
            "id": key, "document_id": f"{document.key}-D1", "sending_mode": "APPROVED_PLATFORM",
            "status": "PROCESSED", "invoice": _billed(_invoice(document)), **archive,
            "delivery_statuses": [_step(document, event) for event in self.network.events(document)]}], "recipients")

    def _archive(self, _request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        document = self.find(given["key"])
        if document is None or not document.content or given["recipient"] != f"{document.key}-R1":
            return self._missing()
        return _zip(document.submission.filename, document.content)

    def _message_archive(self, _request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        key, _, step = given["key"].rpartition("-C")
        document = self.find(key)
        event = next((one for one in self.network.events(document) if one.key == step), None) if document else None
        if event is None:
            return self._missing()
        return _zip("cdar.xml", fields_document({
            "invoice": key, "status": _word(event), "at": _instant(event.at),
            "note": "Messaggio scritto dal simulatore di einvoice: non è un CDAR"}).body)

    # ── ciò che arriva ────────────────────────────────────────────────
    def _incoming(self, request: SimRequest, _given: Mapping[str, str], _plan: Plan) -> SimResponse:
        """Le fatture ricevute, dalla più recente se non si chiede altro."""
        arrivals = self.arrivals.all() if self.arrivals else []
        rising, falling = (request.query.get(name, "").split(",") for name in ("sort", "desc"))
        if "creation_date" not in rising or "creation_date" in falling:
            arrivals.reverse()
        return self._page(request, [_arrived(one) for one in arrivals], "incoming_invoices")

    def _incoming_one(self, _request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        arrival = self.arrivals.find(given["key"]) if self.arrivals else None
        return json_response(_arrived(arrival)) if arrival else self._missing()

    def _incoming_file(self, _request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        arrival = self.arrivals.find(given["key"]) if self.arrivals else None
        return SimResponse(200, {"Content-Type": "application/pdf"}, _pdf(arrival.content)) if arrival \
            else self._missing()

    # ── le risposte ───────────────────────────────────────────────────
    def _message(self, request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        """Un messaggio di ciclo di vita, in bozza."""
        about = _form_fields(request).get("metadata")
        if not isinstance(about, dict):
            return self._no("ATTRIBUTE_MANDATORY", "metadata: manca, o non è JSON")
        wrong = _wrong_message(about)
        if wrong is not None:
            return self._no(*wrong)
        found = self._sent_one(about) if given["origin"] == "invoice" else self._received_one(about)
        if found is None:
            return self._missing()
        done, answers = found
        if _LAST.intersection((*done, *(one["word"] for one in answers))):
            return self._no("LIFECYCLE_IS_COMPLETE", "Il ciclo di vita della fattura è finito")
        key = self.network.ids.text()
        keep(self._messages, key, (answers, about))
        return json_response({"id": key, "creation_date": _instant(self.network.now()), "flow_type": "EMISSION",
                              "status": "DRAFT"}, 201)

    def _sent_one(self, about: Mapping[str, Any]) -> tuple[list[str], list[dict[str, Any]]] | None:
        """Gli stati di una fattura inviata, e le risposte date su di lei."""
        document = self.find(str(about.get("sending_id")))
        if document is None or about.get("recipient_id") != f"{document.key}-R1":
            return None
        return ([_word(event) for event in self.network.events(document)],
                document.notes.setdefault("responses", []))

    def _received_one(self, about: Mapping[str, Any]) -> tuple[list[str], list[dict[str, Any]]] | None:
        arrival = self.arrivals.find(str(about.get("incoming_invoice_id"))) if self.arrivals else None
        return ([], arrival.responses) if arrival else None

    def _message_sent(self, _request: SimRequest, given: Mapping[str, str], _plan: Plan) -> SimResponse:
        if given["key"] not in self._messages:
            return self._missing()
        message = self._messages[given["key"]]
        if message is None:
            return self._no("STATUS_IS_NOT_DRAFT", "Il messaggio è già partito")
        answers, about = message
        answers.append({"word": about["lifecycle_status"], **{
            name: value for name, value in about.items() if name != "lifecycle_status"}})
        self._messages[given["key"]] = None
        return SimResponse(200)


# ── leggere ────────────────────────────────────────────────────────────


def _too_long(sent: Mapping[str, Any], lengths: Mapping[str, int]) -> str:
    return next((f"{name}: al massimo {most} caratteri" for name, most in lengths.items()
                 if len(str(sent.get(name) or "")) > most), "")


def _wrong_message(about: Mapping[str, Any]) -> tuple[str, str] | None:
    """Ciò che in un messaggio non va: il codice e il perché."""
    word, details = str(about.get("lifecycle_status")), about.get("rejection_details") or {}
    if about.get("role") not in _CREATED_BY:
        return "ROLE_NOT_ALLOWED", "role: BY o SE"
    if word not in _CREATED_BY[about["role"]]:
        return "LIFECYCLE_STATUS_NOT_ALLOWED", f"lifecycle_status: {word} non è fra quelli di {about['role']}"
    if details.get("code") and details["code"] not in _REASONS.get(word, ()):
        return "ATTRIBUTE_INVALID", f"rejection_details.code: non va con {word}"
    wrong = _too_long(about, {"name": 150, "note": 2000}) or _too_long(details, {"message": 250})
    if wrong:
        return "ATTRIBUTE_TOO_LONG", wrong
    for one in about.get("status_complements") or []:
        amounts = one.get("amounts") or {}
        if one.get("code") not in _AMOUNTS or not isinstance(amounts.get("amount"), int | float):
            return "ATTRIBUTE_INVALID", "status_complements: servono un codice noto e un importo in numero"
        if "tva_rate" in amounts and amounts["tva_rate"] not in _RATES:
            return "ATTRIBUTE_INVALID", "status_complements.amounts.tva_rate: non è un'aliquota ammessa"
    return None


def _invoice(document: SimulatedDocument) -> Invoice | None:
    try:
        return parse_invoice(document.content)
    except (EInvoiceError, ValueError):
        return None


# ── scrivere ───────────────────────────────────────────────────────────


def _instant(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="seconds")


def _summary(key: str, about: Mapping[str, Any], status: str) -> dict[str, Any]:
    """Un invio, come lo racconta Maileva."""
    return {"id": key, **{name: about[name] for name in ("name", "custom_id") if name in about}, "status": status}


def _word(event: MockEvent) -> str:
    return _STEPS.get(event.key) or _USUAL.get(event.status, "PA_REJECTED")


def _step(document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
    """Uno stato della consegna. Quelli che la rete comunica hanno il loro messaggio CDAR."""
    word = _word(event)
    return {"provider_code": event.key, "code": word, "date": _instant(event.at),
            **({"details": event.message} if word in ("PA_REJECTED", "REFUSED", "HARD_BOUNCE") else {}),
            **({"cdar_file_id": f"{document.key}-C{event.key}"} if event.notification is not None else {})}


def _billed(invoice: Invoice | None) -> dict[str, Any]:
    """I dati che Maileva legge in una fattura."""
    if invoice is None:
        return {}
    return {"invoice_number": invoice.number, "invoice_date": invoice.date.isoformat(),
            "invoice_currency": invoice.currency, "invoice_total_amount": float(invoice.total_document()),
            "invoice_net_payable_amount": float(invoice.total_payable()),
            "tax_breakdowns": [{"amount_without_tax": float(line.taxable), "tax_amount": float(line.tax),
                                "tax_type": "VAT", "tax_rate": f"{line.vat_rate:.2f}"}
                               for line in invoice.vat_summary()]}


def _arrived(arrival: SimulatedArrival) -> dict[str, Any]:
    invoice = arrival.invoice
    return {"id": arrival.key, "sender": {"company_name": invoice.seller.name} if invoice else {},
            "invoice": _billed(invoice), "creation_date": _instant(arrival.at), "status": "PROCESSED",
            "archive_url": f"/incoming_invoices/{arrival.key}/download_archive"}


def _pdf(xml: bytes) -> bytes:
    """Il file di una fattura ricevuta: un PDF che porta con sé l'XML."""
    return (b"%%PDF-1.7\n1 0 obj\n<< /Type /EmbeddedFile /Length %d >>\nstream\n" % len(xml)
            + xml + b"\nendstream\nendobj\ntrailer\n<< >>\n%%EOF\n")


def _zip(name: str, content: bytes) -> SimResponse:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content)
    return SimResponse(200, {"Content-Type": "application/zip"}, packed.getvalue())
