"""Aruba Fatturazione Elettronica: accesso, rinnovo, invio, stato, callback.

La forma viene dalla documentazione pubblica
(https://fatturazioneelettronica.aruba.it/apidoc/docs.html, 1.25.0, letta il
2026-12-26): risposte e scadenze dell'accesso, dati dell'utente (§5), limiti
(§3), controlli sincroni coi loro codici (§7.6.1), campi di ``getByFilename``
(§8.3), callback (§13), simulatore di SdI (§14.2). Ciò che arriva sta in
:mod:`.aruba_inbox`.

Non sono documentati, e qui sono nostri: il corpo di un 401 e di un 429, e la
risposta a un nome di file che non esiste (404, come per le altre ricerche).

**Regole applicate.** ``IdTrasmittente`` deve essere quello di Aruba PEC (0094),
il base64 deve essere valido (0098), il file sta in 5 MB (0033) e non si manda
due volte (0034). Le altre le applica SdI, col suo codice di scarto.

**Codici chiesti per nome.** Quelli di Aruba hanno quattro cifre e arrivano
subito, nella risposta all'invio: ``rejected:0097`` (spazio esaurito). Quelli di
SdI ne hanno cinque e arrivano con lo stato: ``rejected:00404``.
``forbidden@access`` è un'utenza scaduta, che entra ma non può inviare.
"""
from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, ClassVar

from ...mock.model import MockEvent
from ...mock.sdi import unwrap_p7m
from ...mock.token import MockToken, base36
from ..ids import pack_state, unpack_state
from ..model import SimRequest, SimResponse, decode_base64, json_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import COMMON_OPERATIONS, Fault, Plan
from .aruba_inbox import INBOX_OPERATIONS, ArubaArrivals, ArubaInbox, moment, page_of
from .base import Limit, Service, Settings, Webhook, keep

__all__ = ["ArubaService", "ARUBA_TRANSMITTER"]

#: Il codice fiscale di Aruba PEC, obbligatorio in ``IdTrasmittente`` (§7.1).
ARUBA_TRANSMITTER = "01879020517"
_MAX_FILE = 5 * 1000 * 1000
_TOKEN_SECONDS, _REFRESH_SECONDS = 1800, 3600

#: I controlli sincroni (§7.6.1): codice → ``errorDescription``.
_CHECKS = {
    "0001": "Errore imprevisto generico",
    "0002": "Errore parametri in input: dataFile, formato fattura errato o non presente",
    "0012": "Errore di autenticazione al sistema", "0013": "Errore in fase di salvataggio dati",
    "0033": "Il file inviato supera la dimensione massima", "0034": "File già inviato di recente",
    "0092": "Errore in validazione XSD", "0093": "Errore deleghe non valide",
    "0094": "La fattura che stai inviando contiene ID e/o contatti dei trasmittenti differenti dai "
            "dati dell’intermediario Aruba PEC.",
    "0095": "Servizio momentaneamente non disponibile. Il controllo dei permessi è fallito. Si prega "
            "di riprovare più tardi.",
    "0096": "Errore di validazione",
    "0097": "Spazio esaurito o non sufficiente, è necessario effettuare un aumento di spazio.",
    "0098": "Formato Base64 non valido."}
#: Passo della rete → parola di Aruba («Stati delle fatture», §8.1).
_WORDS = {"T0": "Inviata", "PEND": "Presa in carico", "ERR": "Errore elaborazione",
          "NS": "Scartata", "RC": "Consegnata", "RC2": "Consegnata", "MC": "Non consegnata",
          "AT": "Recapito impossibile", "NE+": "Accettata", "NE-": "Rifiutata",
          "DT": "Decorrenza termini"}
#: Passo della rete → ``notifyType``; e al contrario, lo scenario da mettere in scena.
_NOTIFY = {"RC2": "RC", "NE+": "NE_EC01", "NE-": "NE_EC02"}
_SCENARIO_OF = {"NS": "rejected", "RC": "delivered", "MC": "not_delivered", "AT": "not_delivered",
                "NE_EC01": "accepted", "NE_EC02": "refused", "DT": "deadline_passed"}
_TRANSMITTER = re.compile(
    rb"<IdTrasmittente>\s*<IdPaese>\s*IT\s*</IdPaese>\s*<IdCodice>\s*([^<\s]+)\s*</IdCodice>")
_ISSUED = re.compile(rb"<DatiGeneraliDocumento>.{0,200}?<Data>(\d{4}-\d{2}-\d{2})</Data>", re.DOTALL)
#: Il nome che Aruba assegna: la partita IVA è di comodo, il resto è lo stato.
_NAME = re.compile(r"^IT0{11}_SIM([0-9A-Z]{25})\.xml\.p7m$")


def _name_of(token: MockToken) -> str:
    return f"IT{'0' * 11}_SIM{base36(pack_state(token)).upper().zfill(25)}.xml.p7m"


def _http_date(value: datetime) -> str:
    return f"{value:%a, %d %b %Y %H:%M:%S} GMT"


class ArubaService(Service):
    shape = "aruba"
    operations: ClassVar[tuple[str, ...]] = (*COMMON_OPERATIONS, "refresh", "notify", *INBOX_OPERATIONS)
    documented_limits = (Limit(("auth", "refresh"), 1, 60), Limit(("send",), 30, 60),
                         Limit(("status", "lookup"), 12, 60), Limit(("inbox", "file"), 12, 60),
                         Limit(("evidence",), 12, 60), Limit(("metadata",), 12, 60))

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        #: Impronta di un file già preso: rimandarlo è uno 0034.
        self._sent: dict[str, bool] = {}
        self._inbox = ArubaInbox(self)

    def route(self, request: SimRequest) -> str | None:
        path, post = request.path, request.method == "POST"
        if not post and path.endswith("/auth/userInfo"):
            return "access"
        if post and path.endswith("/auth/signin"):
            return "refresh" if request.form().get("grant_type") == "refresh_token" else "auth"
        if post and path.endswith(("/services/invoice/upload", "/services/invoice/uploadSigned")):
            return "send"
        if post and path.endswith("/services/sdisimulator/notificationOut"):
            return "notify"
        if request.method == "GET" and "/services/invoice/out/" in path:
            return {"getByFilename": "status", "findByUsername": "lookup"}.get(
                path.rpartition("/services/invoice/out/")[2])
        return self._inbox.route(request)

    # ── errori e accesso ──────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        if status == 401 and operation in ("auth", "refresh"):
            return json_response({"error": "invalid_grant", "error_description":
                                  "The user name or password is incorrect."}, 400)
        if status == 401:
            message = "Full authentication is required to access this resource"
        return json_response({"error": message}, status)

    def limited(self, wait: int, operation: str) -> SimResponse:
        # La documentazione non parla di ``Retry-After``: chi integra deve
        # sapere da sé quanto aspettare.
        return self.error(429, "Too Many Requests", operation=operation)

    def authorized(self, request: SimRequest) -> bool:
        scheme, value = request.credentials()
        return scheme == "bearer" and self.token_is_valid(value, "A")

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation in ("auth", "refresh"):
            return self._signin(request, operation)
        if operation == "send":
            return self._upload(request, plan)
        if operation == "notify":
            return self._notify(request)
        if operation in INBOX_OPERATIONS:
            return self._inbox.answer(request, operation)
        return self._detail(request.query.get("filename", ""))

    def _signin(self, request: SimRequest, operation: str) -> SimResponse:
        form = request.form()
        if operation == "refresh":
            good = self.token_is_valid(form.get("refresh_token", ""), "R")
        else:
            good = (form.get("grant_type") == "password"
                    and self.accepts("username", form.get("username", ""))
                    and self.accepts("password", form.get("password", "")))
        if not good:
            return self.error(401, "", operation=operation)
        now = self.network.now()
        return json_response({
            "access_token": self.issue_token("A", _TOKEN_SECONDS), "token_type": "bearer",
            "expires_in": _TOKEN_SECONDS, "refresh_token": self.issue_token("R", _REFRESH_SECONDS),
            "userName": form.get("username") or "simulator", "as:client_id": "Auth",
            ".issued": _http_date(now),
            ".expires": _http_date(now + timedelta(seconds=_TOKEN_SECONDS))})

    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        if fault.name == "forbidden" and operation == "access":
            return self._user(expired=True)
        return super().refuse(fault, operation)

    def account(self, request: SimRequest) -> SimResponse:
        return self._user(expired=False)

    def _user(self, *, expired: bool) -> SimResponse:
        """``userInfo`` (§5.3). «expired: true se l'utenza è scaduta o sospesa»."""
        ends = self.network.now() + timedelta(days=-1 if expired else 365)
        return json_response({
            "username": str(self.settings.credentials.get("username") or "simulator"), "pec": "",
            "userDescription": "Utente di prova", "countryCode": "IT", "vatCode": "0" * 11,
            "fiscalCode": "0" * 11,
            "accountStatus": {"expired": expired, "expirationDate": f"{ends:%Y-%m-%d}"},
            "usageStatus": {"usedSpaceKB": 0, "maxSpaceKB": 1048576}})

    # ── invio ─────────────────────────────────────────────────────────
    def _refused(self, content: bytes | None, digest: str, asked: str = "") -> str:
        """Il codice del primo controllo sincrono che il file non passa."""
        if content is None:
            return "0098"
        if len(content) > _MAX_FILE:
            return "0033"
        found = _TRANSMITTER.search(unwrap_p7m(content))
        if found is None or found.group(1).decode("ascii", "replace") != ARUBA_TRANSMITTER:
            return "0094"
        return "0034" if digest in self._sent else asked

    def _upload(self, request: SimRequest, plan: Plan) -> SimResponse:
        content = decode_base64(request.json_object().get("dataFile"))
        digest = hashlib.sha256(content or b"").hexdigest()
        outcome, _, codes = plan.outcome.partition(":")
        code = self._refused(content, digest, codes if re.fullmatch(r"\d{4}", codes) else "")
        if content is not None and not code and outcome == "duplicate":
            # Già inviato vuol dire che un primo invio c'è, e che si ritrova.
            self._take(content, digest, replace(plan, outcome="auto"))
            code = self._refused(content, digest)
        if content is None or code:
            return json_response({"errorCode": code, "uploadFileName": None,
                                  "errorDescription": _CHECKS.get(code, "Errore generico")})
        document = self._take(content, digest, plan)
        return json_response({
            "errorCode": "" if request.path.endswith("uploadSigned") else "0000",
            "errorDescription": f"Operazione effettuata - {self.network.ids.hexadecimal(32).lower()}",
            "uploadFileName": document.key})

    def _take(self, content: bytes, digest: str, plan: Plan) -> SimulatedDocument:
        submission = self.network.submit(content, filename=self.file_name(content), plan=plan,
                                         standard="fatturapa")
        # Le ricevute di SdI citano il nome che Aruba ha dato al file.
        submission.filename = _name_of(MockToken.decode(submission.provider_id))
        keep(self._sent, digest, True)
        return self.network.remember(submission.filename, submission, plan)

    # ── stato ─────────────────────────────────────────────────────────
    def find(self, key: str) -> SimulatedDocument | None:
        found = _NAME.match(key)
        return self.network.find(key, unpack_state(int(found.group(1), 36)) if found else None)

    def _detail(self, name: str) -> SimResponse:
        document = self.find(name)
        if document is None:
            return self.error(404, "Fattura non trovata")
        return json_response(self._told(document, self.network.read(document)[-1]))

    def search(self, request: SimRequest) -> SimResponse:
        """``findByUsername`` (§8.2): le fatture create in un periodo, a pagine."""
        return page_of(request, list(self.network.documents.values()), lambda d: d.submission.submitted_at,
                       lambda d: self._told(d, self.network.events(d)[-1])
                       ) or self.error(400, "Richiesta non valida")

    @staticmethod
    def _told(document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
        """Una fattura come la raccontano ``getByFilename`` e ``findByUsername``."""
        number = document.submission.document[0] if document.submission.document else None
        issued = _ISSUED.search(document.content)
        failed = event.key == "ERR"
        return {
            "errorCode": None, "errorDescription": None, "id": document.network_id,
            "sender": None, "receiver": None,
            "invoiceType": "FPA12" if document.submission.workflow.key == "sdi.pa" else "FPR12",
            "docType": "out", "filename": document.key,
            "invoices": [{"invoiceDate": (
                f"{issued.group(1).decode('ascii')}T00:00:00.000Z" if issued else None),
                          "number": number, "status": _WORDS.get(event.key, event.native_status),
                          "statusDescription": event.message if failed else None}],
            "username": "simulator", "lastUpdate": moment(event.at),
            "creationDate": moment(document.submission.submitted_at),
            "idSdi": None if failed or event.key == "PEND" else document.network_id,
            "pddAvailable": False}

    def _notify(self, request: SimRequest) -> SimResponse:
        """§14.2: associa a una fattura la notifica chiesta, al posto di quella che avrebbe avuto."""
        fields = request.json_object()
        name, kind = str(fields.get("invoiceFileName")), str(fields.get("notificationType"))
        document = self.find(name)
        if document is None or kind not in _SCENARIO_OF:
            return self.error(404 if document is None else 400, "Richiesta non valida")
        document.submission.scenario = document.submission.workflow.resolve(_SCENARIO_OF[kind])
        self.network.documents[name] = document
        return json_response({"invoiceFileName": name, "notificationType": kind,
                              "notificationFileName": f"IT{name.split('.')[0]}_356.xml"}, 201)

    # ── ciò che arriva ────────────────────────────────────────────────
    @property
    def arrivals(self) -> ArubaArrivals:
        return self._inbox.arrivals

    def arrival_webhooks(self) -> list[Webhook]:
        return self._inbox.webhooks()

    # ── callback ──────────────────────────────────────────────────────
    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        return [self.webhook(document, event, self._callback(document, event))
                for event in self.network.notified(document, every_step=True)]

    def _callback(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
        at = event.at.isoformat(timespec="milliseconds")
        payload: dict[str, Any] = {"username": "simulator", "countryCode": "IT",
                                   "vatCode": "0" * 11, "fiscalCode": "0" * 11}
        if event.artifact is None:
            failed = event.key == "ERR"
            return {**payload, "invoiceFileName": document.key,
                    "sdiIdentification": None if failed else document.network_id,
                    "status": "Errore Elaborazione" if failed else "Inviata",
                    "errorDescription": event.message if failed else None, "updateDate": at}
        return {**payload, "inOut": "OUT", "notifyType": _NOTIFY.get(event.key, event.key),
                "sdiIdentification": document.network_id, "notifyFileName": event.artifact.name,
                "notifyXmlBase64": base64.b64encode(event.artifact.content).decode("ascii"),
                "notificationDate": at}
