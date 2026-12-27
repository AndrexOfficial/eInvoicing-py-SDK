"""Banqup (Unifiedpost): il cliente, il documento, il suo file, la convalida, la consegna.

Le forme sono quelle di https://docs.btx.banqup.com/docs/, lette il 2026-12-26: le ricette
``recipes/e-invoicing/generate-ubl``, ``create-send-sales-invoices`` e ``process-purchase-invoices`` per
l'ordine delle chiamate, ``api-guides/e-invoicing/document-validation`` e ``sales-invoice-flow`` per gli errori e
gli stati, e la pagina di ogni operazione (:mod:`._unifiedpost_words`).

Sono nostri, perché la documentazione non li dice: il 409 a una chiave (``externalKey``) già usata; la chiave e
il numero di nuovo liberi quando il documento si elimina, e il numero anche quando la rete lo respinge; la
convalida già finita alla prima lettura; la regola di Peppol al posto del campo; il rifiuto di eliminare ciò che
è partito e di un corpo in un'approvazione; quelli del servizio che tiene i file (400 a chi gli manda il token,
403 a un indirizzo scaduto).

L'identificativo nasce prima del file e porta l'esito chiesto allo scenario. Un altro processo, che non ha visto
il documento, lo racconta come già consegnato.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, ClassVar
from urllib.parse import unquote

from ...formats.base import RenderedDocument
from ...mock.model import MockEvent
from ...mock.token import MockToken
from ...mock.workflows import WORKFLOWS
from ...transport._address import SIMULATOR_DOMAIN
from ..arrivals import ARRIVAL_MARK, SimulatedArrival
from ..ids import TEXT_MARK
from ..model import SimRequest, SimResponse, json_response, text_response
from ..network import SimulatedDocument, SimulatedNetwork, is_customer_refusal, standard_of
from ..scenarios import Plan
from . import _unifiedpost_words as words
from ._links import SignedLinks, origin_of
from .base import _ID_MAX, Settings, keep
from .hub import HubService

__all__ = ["UnifiedpostService"]

#: Quanto vale l'indirizzo di un file (``X-Goog-Expires=3600``).
_LINK_LIFE = timedelta(hours=1)
_CHANNELS = frozenset({"peppol", "email"})
_NAMESPACE = "com.unifiedpost.btx.connectors"
#: Le parole di ``status.document``: le altre che un esito può avere sono di ``status.delivery``.
_ANSWERS = {"approve": "FULLY_APPROVED", "dispute": "DISPUTED", "refuse": "REFUSED"}
_CUSTOMER = ("addresses", "globalIdentifiers", "metadata", "relationTypes", "tags", "type")
_READABLE = b"%PDF-1.4\n%%EOF\n"
_UNKNOWN = "Document UUID could not be found"


@dataclass
class _File:
    """Un file dichiarato, e il suo contenuto quando arriva."""

    told: dict[str, Any]
    content: bytes = b""


@dataclass
class _Sale:
    """Un documento di vendita, da quando nasce."""

    key: str
    at: datetime
    #: Ciò che ha scritto chi l'ha creato.
    told: dict[str, Any]
    #: Lo scenario di quell'invio: la consegna lo segue.
    plan: Plan
    files: list[_File] = field(default_factory=list)
    #: Gli errori dell'ultima convalida; ``None`` finché non è stata chiesta.
    errors: dict[str, list[str]] | None = None

    @property
    def validated(self) -> bool:
        return self.errors == {}


class UnifiedpostService(HubService):
    """Le API di Banqup, dentro uno spazio; l'accesso è quello di ogni hub."""

    operations = (*HubService.operations, "customer", "create", "representation", "upload",  # type: ignore[assignment]
                  "download", "validate", "validation", "delete")
    #: Un file va e viene col suo indirizzo, senza il token.
    open_operations: ClassVar[tuple[str, ...]] = (*HubService.open_operations, "upload", "download")
    public_operations: ClassVar[tuple[str, ...]] = ("upload", "download")

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._links = SignedLinks(network, _LINK_LIFE)
        self._sales: dict[str, _Sale] = {}
        #: I documenti eliminati: il loro identificativo non apre più niente.
        self._removed: dict[str, bool] = {}
        #: Recapito di Peppol → identificativo dell'azienda in anagrafica.
        self._customers: dict[str, str] = {}

    # ── a che cosa serve una richiesta ────────────────────────────────
    @staticmethod
    def _where(request: SimRequest) -> dict[str, str]:
        """I pezzi dell'indirizzo: lo spazio, il documento, la risposta."""
        found = next(filter(None, (path.search(request.path) for _method, path, _use in words.ROUTES)), None)
        return {name: unquote(text) for name, text in found.groupdict().items()} if found else {}

    def route(self, request: SimRequest) -> str | None:
        signing_in = self.access.operation(request)
        if signing_in:
            return signing_in
        if words.FILE.search(request.path):
            return {"PUT": "upload", "GET": "download"}.get(request.method)
        use = next((use for method, path, use in words.ROUTES
                    if request.method == method and path.search(request.path)), None)
        if use == "list":
            return {"SALES": "lookup", "PURCHASES": "inbox"}.get(request.query.get("folder", ""), "access")
        if use == "read":
            return "validation" if "validationData" in request.query.get("include", "") else "status"
        if use == "files":
            return "file" if self._where(request)["id"].startswith(ARRIVAL_MARK) else "representation"
        return use

    def begins(self, request: SimRequest, operation: str) -> bool:
        """Un invio comincia col suo documento. Una chiave già vista riprende quello di prima, e una
        consegna non riuscita si ritenta."""
        if operation == "create":
            return self._with_key(request) is None
        sent = self.network.documents.get(self._where(request).get("id", "")) if operation == "send" else None
        return sent is not None and self._word(sent, self.network.events(sent)[-1]) == "DELIVERY_FAILED"

    def private_parts(self, request: SimRequest) -> tuple[str, ...]:
        return tuple(value for name, value in self._where(request).items() if name == "space")

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        usual = super().error(status, message, operation=operation)  # ricorda che un token è stato rifiutato
        if operation in self.public_operations:
            return text_response(message, status)
        return usual if operation in self.open_operations else words.problem(status, message, self.network.now())

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        space = self._where(request).get("space")
        if space is not None and self.authorized(request) and not self.accepts("company_id", space):
            return self.error(404, "Space UUID could not be found", operation=operation)
        return super().respond(request, operation, plan)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("auth", "refresh"):
            return self.access.sign_in(request)
        if operation == "create":
            return self._create(request, plan)
        if operation == "send":
            return self._deliver(request, plan)
        return {"customer": self._customer, "representation": self._representations, "file": self._representations,
                "upload": self._upload_file, "download": self._download_file, "validate": self._validate,
                "validation": self._read, "status": self._read, "delete": self._delete, "inbox": self.search,
                "respond": self._respond}[operation](request)

    # ── un invio ──────────────────────────────────────────────────────
    def _customer(self, request: SimRequest) -> SimResponse:
        """L'azienda con quel recapito: quella che c'è già, o una nuova."""
        sent = request.json_object()
        missing = [name for name in _CUSTOMER if name not in sent]
        if missing or sent["type"] not in ("BUSINESS", "PERSON"):
            return self.error(422, f"mancano {', '.join(missing)}" if missing else "type: BUSINESS o PERSON")
        participant = str(sent["globalIdentifiers"].get("global:participantId") or "")
        key, known = words.uuid(f"customer:{participant or request.body!r}"), participant in self._customers
        keep(self._customers, participant or key, key)
        return json_response(words.connection(sent, key, self.network.now()), 200 if known else 201)

    def _with_key(self, request: SimRequest) -> _Sale | None:
        """Il documento che ha già la chiave di questa richiesta."""
        key = request.json_object().get("externalKey")
        return next((sale for sale in self._sales.values() if key and sale.told.get("externalKey") == key), None)

    def _create(self, request: SimRequest, plan: Plan) -> SimResponse:
        sent = request.json_object()
        wrong = words.wrong_request(sent, self._customers.values())
        if wrong:
            return self.error(400, wrong)
        if self._with_key(request) is not None:
            return self.error(409, "externalKey: nello spazio c'è già un documento con questa chiave")
        sale = _Sale(self._minted(plan), self.network.now(), sent, plan)
        keep(self._sales, sale.key, sale)
        lines = [{"id": words.uuid(f"{sale.key}/line/{place}"), "sequence": place, "data": line}
                 for place, line in enumerate(sent.get("lines") or [], start=1)]
        return json_response({"timestamps": self._stamp(sale.at), "lines": lines, "customCategories": {},
                              "connections": sent.get("connections") or [], **self._opened(sale, request)}, 201)

    def _minted(self, plan: Plan) -> str:
        """L'identificativo, con dentro lo stato che avrà."""
        network, outcome = WORKFLOWS["peppol"], plan.outcome.partition(":")[0]
        token = MockToken(
            workflow=network.key, scenario=network.default if outcome == "auto" else network.resolve(outcome),
            submitted_at=self.network.now().replace(microsecond=0), step=plan.step,
            seed=self.network.ids.text()[-9:].lower())
        return TEXT_MARK + token.encode(_ID_MAX - len(TEXT_MARK))

    def _sale(self, request: SimRequest) -> _Sale | None:
        return self._sales.get(self._where(request).get("id", ""))

    # ── i file ────────────────────────────────────────────────────────
    def _representations(self, request: SimRequest) -> SimResponse:
        """I file di un documento: l'elenco, o il posto per uno nuovo."""
        key = self._where(request)["id"]
        arrival, sale = self.arrivals.find(key) if self.arrivals else None, self._sales.get(key)
        if arrival is not None:
            told = [self._placed(request, key, place, file, arrival.at)
                    for place, file in enumerate(_files_of(arrival))]
        elif sale is None:
            return self.error(404, _UNKNOWN)
        elif request.method == "POST":
            sent = request.json_object()
            if not all(isinstance(sent.get(name), str) and sent[name] for name in ("type", "filename", "contentType")):
                return self.error(400, "servono type, filename e contentType")
            sale.files.append(_File(sent))
            return json_response(self._placed(request, key, len(sale.files) - 1, sale.files[-1], sale.at), 201)
        else:
            told = [self._placed(request, key, place, file, sale.at) for place, file in enumerate(sale.files)]
        return json_response({"document_representations": told, "currentPage": 0, "pageSize": 20})

    def _placed(self, request: SimRequest, key: str, place: int, file: _File, at: datetime) -> dict[str, Any]:
        """Un file col suo indirizzo, sull'host che li tiene. Dietro una porta li tiene il simulatore."""
        here = f"https://files.{SIMULATOR_DOMAIN}" if request.host.endswith(SIMULATOR_DOMAIN) else origin_of(request)
        link = f"{here}/pending/{key}/{place}?X-Goog-Expires=3600&X-Goog-Signature={self._links.mark(f'{key}/{place}')}"
        return words.representation(file.told, key=key, place=place, link=link, at=at,
                                    status="VIRUS_SCANNED" if file.content else "AWAITING_UPLOAD")

    def _linked(self, request: SimRequest) -> tuple[str, int] | SimResponse:
        """Di quale file parla un indirizzo, o il rifiuto."""
        if request.header("Authorization"):
            return text_response("Only one auth mechanism allowed", 400)
        key, _, place = self._links.read(request.query.get("X-Goog-Signature", "")).rpartition("/")
        return (key, int(place)) if key else text_response("The provided token has expired.", 403)

    def _upload_file(self, request: SimRequest) -> SimResponse:
        linked = self._linked(request)
        if isinstance(linked, SimResponse):
            return linked
        sale = self._sales.get(linked[0])
        if sale is None:
            return text_response("NoSuchUpload", 404)
        file = sale.files[linked[1]]
        if request.header("Content-Type") != file.told["contentType"]:
            return text_response("SignatureDoesNotMatch: Content-Type", 403)
        if len(request.body) != file.told.get("fileSize", len(request.body)):
            return text_response("Il file non è lungo quanto dichiarato in fileSize", 400)
        file.content = request.body
        return SimResponse(200)

    def _download_file(self, request: SimRequest) -> SimResponse:
        linked = self._linked(request)
        if isinstance(linked, SimResponse):
            return linked
        arrival = self.arrivals.find(linked[0]) if self.arrivals else None
        files = _files_of(arrival) if arrival else self._sales[linked[0]].files
        return SimResponse(200, {"Content-Type": files[linked[1]].told["contentType"]}, files[linked[1]].content)

    # ── la convalida e la consegna ────────────────────────────────────
    def _validate(self, request: SimRequest) -> SimResponse:
        sale, dry = self._sale(request), request.json_object().get("dryRun", False)
        if sale is None:
            return self.error(404, _UNKNOWN)
        if not isinstance(dry, bool):
            return self.error(400, "dryRun: vero o falso")
        if not sale.validated:  # «Returns 202 immediately if already VALIDATED»
            sale.errors = self._wrong_in(sale)
        return SimResponse(202)

    def _wrong_in(self, sale: _Sale) -> dict[str, list[str]]:
        """Gli errori di un documento: codice → dove."""
        found = words.totals_and_fields(sale.told)
        file = next((file for file in sale.files if file.content and file.told["type"] == words.UBL), None)
        if file is None:
            found.setdefault("document.field.missing", []).append("representations")
        else:
            rules = self.network.environment.check(RenderedDocument(
                standard=standard_of(file.content, "ubl"), content=file.content, mime="application/xml",
                filename=str(file.told["filename"])))
            broken = [rule.code for rule in rules if rule.blocking]
            found |= {"document.semanticError": broken} if broken else {}
        if not self._matches_customer(sale):
            found["document.connection"] = ["customer"]
        if any(self._same_number(sale, other) for other in self._sales.values()):
            found["document.number.duplicate"] = ["documentNumber"]
        return found

    def _matches_customer(self, sale: _Sale) -> bool:
        """Il cliente scritto nella fattura è quello a cui il documento è legato."""
        head = sale.told.get("metadata") or {}
        named = ((head.get("customer") or {}).get("globalIdentifiers") or {}).get("global:participantId")
        linked = [one["id"] for one in sale.told.get("connections") or [] if one["relationType"] == "CUSTOMER"]
        return named in self._customers and linked == [self._customers[named]]

    def _same_number(self, sale: _Sale, other: _Sale) -> bool:
        """Un altro documento con lo stesso numero, nello stesso anno, che la rete non ha respinto."""
        ours, theirs = (((one.told.get("metadata") or {}).get("documentNumber"),
                         str((one.told.get("metadata") or {}).get("issueDate"))[:4]) for one in (sale, other))
        sent = self.network.documents.get(other.key)
        return other is not sale and ours == theirs and not (sent is not None and sent.rejected)

    def _deliver(self, request: SimRequest, plan: Plan) -> SimResponse:
        """Affida il file alla rete."""
        sale, sent = self._sale(request), request.json() if request.body.strip() else {}
        if sale is None:
            return self.error(404, _UNKNOWN)
        if not isinstance(sent, dict):
            return self.error(400, "Malformed request body")
        channel = sent.get("connectorOverride")
        if channel is not None and (channel.get("namespace") != _NAMESPACE or channel.get("name") not in _CHANNELS):
            return self.error(422, "connectorOverride: questo spazio non ha quel canale")
        if not sale.validated:
            return words.problem(409, "Il documento non è convalidato", self.network.now(), "DOCUMENT_NOT_VALIDATED")
        before = self.network.documents.get(sale.key)
        if before is not None:
            if self._word(before, self.network.events(before)[-1]) != "DELIVERY_FAILED":
                return words.problem(409, "La consegna è già cominciata", self.network.now())
            del self.network.documents[sale.key]  # lo stesso documento, un'altra consegna
        file = next(file for file in sale.files if file.content)
        submission = self.network.submit(file.content, filename=str(file.told["filename"]), plan=plan, standard="ubl")
        self.network.remember(sale.key, submission, plan, channel=(channel or {}).get("name", ""))
        return SimResponse(202)

    def _delete(self, request: SimRequest) -> SimResponse:
        sale = self._sale(request)
        if sale is None:
            return self.error(404, _UNKNOWN)
        if sale.key in self.network.documents:
            return self.error(409, "Il documento è già partito")
        del self._sales[sale.key]
        keep(self._removed, sale.key, True)
        return SimResponse(204)

    # ── ciò che si legge ──────────────────────────────────────────────
    def _word(self, document: SimulatedDocument, event: MockEvent) -> str:
        return "REFUSED" if is_customer_refusal(event) else self.dialect.word(document, event) or "SENDING"

    def _status(self, document: SimulatedDocument, event: MockEvent) -> dict[str, str]:
        """Lo stato di un documento partito: ciò che ha detto il cliente sta accanto alla consegna."""
        word = self._word(document, event)
        answered = word in _ANSWERS.values()
        return {"pay": "WONT_BE_PAID" if word == "REFUSED" else "UNPAID", "document": word if answered else "VALIDATED",
                "delivery": "SENT" if answered else word}

    @staticmethod
    def _stamp(at: datetime) -> dict[str, str]:
        return {"createdAt": words.instant(at), "updatedAt": words.instant(at)}

    def _opened(self, sale: _Sale, request: SimRequest, *, read: bool = False) -> dict[str, Any]:
        """Un documento di vendita. ``read`` dice che se ne sta guardando lo stato."""
        sent = self.network.documents.get(sale.key)
        status = {"pay": "UNPAID", "document": "VALIDATED" if sale.validated else "AWAITING_VALIDATION"}
        if sent is not None:
            status = self._status(sent, (self.network.read if read else self.network.events)(sent)[-1])
        return words.document(sale.told, key=sale.key, space=self._where(request)["space"], at=sale.at, status=status)

    def _purchase(self, arrival: SimulatedArrival, request: SimRequest) -> dict[str, Any]:
        """Un documento ricevuto, con l'ultima risposta che ha avuto."""
        state = _ANSWERS[arrival.responses[-1]["word"]] if arrival.responses else "VALIDATED"
        return words.document(words.invoice_of(arrival.invoice), key=arrival.key, space=self._where(request)["space"],
                              at=arrival.at, status={"pay": "UNPAID", "document": state})

    def _read(self, request: SimRequest) -> SimResponse:
        key, include = self._where(request)["id"], request.query.get("include", "").split(",")
        arrival, sale = self.arrivals.find(key) if self.arrivals else None, self._sales.get(key)
        if arrival is not None:
            return json_response(self._purchase(arrival, request))
        if sale is None:
            return self._elsewhere(key, request)
        told = self._opened(sale, request, read="validationData" not in include)
        sent = self.network.documents.get(key)
        channel = sent.notes.get("channel") if sent is not None else ""
        extra = {"timestamps": self._stamp(sale.at), "validationData": words.validation(sale.errors, key),
                 "processingData": {"spaceExtensions": {_NAMESPACE: {
                     channel: {"sbdhInstanceIdentifiers": [words.uuid(f"{key}:sbdh")]}}}} if channel else {}}
        return json_response({**told, **{name: value for name, value in extra.items() if name in include}})

    def _elsewhere(self, key: str, request: SimRequest) -> SimResponse:
        """Un documento mandato da un altro processo: se ne sa solo lo stato."""
        document = None if key in self._removed else self.find(key)
        if document is None:
            return self.error(404, _UNKNOWN)
        return json_response(words.document(
            {"folder": "SALES", "category": "INVOICE"}, key=key, space=self._where(request)["space"],
            at=document.submission.submitted_at, status=self._status(document, self.network.read(document)[-1])))

    def account(self, request: SimRequest) -> SimResponse:
        return self.search(request)

    def search(self, request: SimRequest) -> SimResponse:
        """L'elenco dei documenti, dal primo creato: le vendite, gli acquisti o tutto."""
        asked, wrong = request.query, words.wrong_filter(request.query)
        if wrong:
            return self.error(400, wrong)
        everything = [(one.at, self._purchase(one, request)) for one in (self.arrivals.all() if self.arrivals else [])]
        everything += [(sale.at, self._opened(sale, request)) for sale in self._sales.values()]
        found = [{**one, "timestamps": self._stamp(at)} if "timestamps" in asked.get("include", "") else one
                 for at, one in sorted(everything, key=lambda pair: pair[0]) if words.fits(one, at, asked)]
        page, size = int(asked.get("page", "0")), int(asked.get("pageSize", "20"))
        return json_response({"documents": found[page * size:(page + 1) * size], "currentPage": page, "pageSize": size})

    # ── le risposte ───────────────────────────────────────────────────
    def _respond(self, request: SimRequest) -> SimResponse:
        """Approvare, contestare o rifiutare una fattura ricevuta. Lo stato cambia subito."""
        where, sent = self._where(request), request.json_object()
        arrival = self.arrivals.find(where["id"]) if self.arrivals else None
        if arrival is None:
            return self.error(404, _UNKNOWN)
        reasons = words.REASONS.get(where["word"])
        if reasons is None and request.body.strip():
            return self.error(400, f"{where['word']} non prende un corpo")
        if reasons is not None and sent.get("reason") not in reasons:
            return self.error(400, f"Missing or invalid {where['word']} reason")
        told = {"word": where["word"], "reason": sent.get("reason"), "note": sent.get("otherReason")}
        arrival.responses.append({name: str(value) for name, value in told.items() if value})
        return SimResponse(202)


def _files_of(arrival: SimulatedArrival) -> list[_File]:
    """La copia leggibile, che Banqup scrive da sé, e la fattura com'è arrivata."""
    pdf = arrival.content.startswith(b"%PDF")
    name = arrival.filename.rpartition(".")[0] or arrival.key
    return [_File({"type": f"{words.PDF}:invoice:1.0", "filename": f"{name}_copy.pdf", "contentType": "application/pdf",
                   "fileSize": len(_READABLE), "main": False, "original": False}, _READABLE),
            _File({"type": "fr.ctc:factur-x-en16931" if pdf else "legal_xml", "filename": arrival.filename,
                   "contentType": "application/pdf" if pdf else "application/xml",
                   "fileSize": len(arrival.content), "main": True, "original": True}, arrival.content)]
