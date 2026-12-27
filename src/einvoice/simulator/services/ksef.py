"""KSeF 2.0: sfida, token, sessione cifrata, stato di una fattura, UPO, fatture ricevute,
una per una e a pacchetti (:mod:`.ksef_exports`).

Percorsi, codici e testi dall'OpenAPI del Ministero (2.11.0-te) e dalla guida
https://github.com/CIRFMF/ksef-docs, letti il 2026-12-26. Il simulatore fa la
parte del Ministero anche nella cifratura: decifra il token, la chiave di
sessione e la fattura con le sue chiavi (:mod:`.ksef_keys`).

**Regole applicate** (``faktury/weryfikacja-faktury.md``):

===  =======================================================================
405  la chiave della sessione non si decifra
410  il venditore non è il NIP con cui si è entrati
430  il file non è un FA leggibile, ha il BOM, o impronta e misura non tornano
435  la fattura non si decifra
440  stesso venditore, tipo e numero di una già accettata
450  la data di emissione è nel futuro
===  =======================================================================

Lo schema XSD di FA(3) non è verificato: il pacchetto non ha un validatore fra
le sue dipendenze. Un NIP mai dato (``0000000000``, il ripiego del trasporto in
ambiente ``simulator``) vale per ogni venditore.

**Il riferimento contiene lo stato**: sessione e fattura insieme bastano a
ricalcolarlo in un altro processo. L'UPO no: cita il file, e lo dà solo il filo
che l'ha ricevuto.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, ClassVar

from ...errors import ProviderConfigError
from ...mock.days import fiscal_day
from ...mock.model import MockEvent
from ...mock.token import SCENARIO_ORDER, MockToken, base36
from ..arrivals import Arrivals, SimulatedArrival
from ..ids import HEX_MARK, TEXT_MARK, pack_fields, token_expiry, unpack_fields
from ..model import SimRequest, SimResponse, decode_base64, json_response, xml_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import COMMON_OPERATIONS, Fault, Plan
from .base import Limit, Service, Settings, keep
from .fields import Route
from .ksef_exports import KsefExports
from .ksef_files import Faktura, ksef_number, read_faktura, write_upo
from .ksef_keys import VALID_FROM, VALID_TO, aes_open, ministry_keys, read_encryption, sha256_base64
from .ksef_repository import KsefRepository
from .ksef_words import (
    INVOICE_STATUS,
    SESSION_CLOSED,
    exception,
    invoice_code,
    not_permitted,
    problem,
    too_many,
    unauthenticated,
)

__all__ = ["KsefService"]

#: Il NIP di chi non l'ha dato: non distingue un venditore dall'altro.
ANY_CONTEXT = "0" * 10
_CHALLENGE_LIFE, _SESSION_LIFE = timedelta(minutes=10), timedelta(hours=12)
#: «kilkanaście minut» e «do 7 dni» (``uwierzytelnianie.md``); la durata del
#: token dell'operazione non è scritta, e qui è nostra.
_ACCESS_SECONDS, _REFRESH_SECONDS, _OPERATION_SECONDS = 15 * 60, 7 * 86400, 45 * 60
_MAX_INVOICES = 10_000

_REFERENCE = re.compile(
    rf"^\d{{8}}-(?:SO|EE)-{HEX_MARK}([0-9A-F]{{5}})-([0-9A-F]{{10}})-([0-9A-F]{{2}})$")
#: I 68 bit liberi di un riferimento: quelli della sessione e quelli della fattura.
_SESSION_BITS = (("step", 16), ("nonce", 52))
_INVOICE_BITS = (("scenario", 4), ("started", 32), ("code", 10), ("ordinal", 14), ("check", 8))
_NOMINAL = 0xFFFF
#: Passo della rete → codice di stato della fattura.
_CODES = {"SENT": 100, "PROC": 150, "PEND": 150, "OK": 200, "ERR": 550}

_ROUTES = tuple((method, Route(path), operation) for method, path, operation in (
    ("POST", "/auth/challenge", "challenge"),
    ("GET", "/security/public-key-certificates", "certificates"),
    ("POST", "/auth/ksef-token", "token"),
    ("GET", "/auth/rev2/{reference}", "auth"),
    ("POST", "/auth/token/redeem", "redeem"),
    ("POST", "/auth/token/refresh", "refresh"),
    ("POST", "/sessions/online", "open"),
    ("POST", "/sessions/online/{session}/invoices", "send"),
    ("POST", "/sessions/online/{session}/close", "close"),
    ("GET", "/sessions/{session}/invoices", "lookup"),
    ("GET", "/sessions/{session}/invoices/{invoice}", "status"),
    ("GET", "/sessions/{session}/invoices/{invoice}/upo", "upo"),
    ("POST", "/invoices/query/metadata", "inbox"),
    ("GET", "/invoices/ksef/{number}", "file"),
    ("POST", "/invoices/exports", "export"),
    ("GET", "/invoices/exports/{reference}", "export_status"),
    ("GET", "/invoice-part/{name}", "export_part")))


@dataclass
class _Login:
    """Un'operazione di autenticazione avviata."""

    reference: str
    nip: str
    started: datetime
    #: ``(codice, testo, dettagli)`` come li darà lo stato.
    verdict: tuple[int, str, list[str]]
    redeemed: bool = False


@dataclass
class _Session:
    """Una sessione interattiva."""

    reference: str
    nip: str
    #: ``None`` se la chiave mandata non si decifra: la sessione si apre lo
    #: stesso e le fatture falliscono dopo, come nel vero KSeF.
    key: bytes | None
    iv: bytes
    opened: datetime
    invoices: int = 0
    closed: bool = False


def _check(session: str, values: dict[str, int]) -> int:
    text = ":".join([session, *(str(values[n]) for n, _bits in _INVOICE_BITS if n != "check")])
    return hashlib.sha256(text.encode()).digest()[0]


def _failed(*details: str, code: int = 450) -> tuple[int, str, list[str]]:
    suffix = " z powodu błędnego tokenu" if code == 450 else ""
    return code, f"Uwierzytelnianie zakończone niepowodzeniem{suffix}", list(details)


class KsefService(Service):
    shape = "ksef"
    operations: ClassVar[tuple[str, ...]] = (
        *COMMON_OPERATIONS, "challenge", "certificates", "token", "redeem", "refresh", "open",
        "close", "upo", "inbox", "file", "export", "export_status", "export_part")
    open_operations = ("challenge", "certificates", "token", "auth", "redeem", "refresh", "export_part")
    # Il token sbagliato non dà un 401: lo dice lo stato dell'autenticazione.
    public_operations = ("challenge", "certificates", "token", "export_part")
    documented_limits = (
        Limit(("challenge", "certificates", "token", "auth", "redeem", "refresh"), 60, 1),
        Limit(("open",), 10, 1), Limit(("open",), 30, 60), Limit(("open",), 120, 3600),
        Limit(("send",), 10, 1), Limit(("send",), 30, 60), Limit(("send",), 180, 3600),
        Limit(("close",), 20, 1), Limit(("close",), 60, 60), Limit(("close",), 240, 3600),
        Limit(("status",), 30, 1), Limit(("status",), 120, 60), Limit(("status",), 1200, 3600),
        Limit(("lookup",), 10, 1), Limit(("lookup",), 20, 60), Limit(("lookup",), 200, 3600),
        Limit(("upo",), 10, 1), Limit(("upo",), 120, 60), Limit(("upo",), 1200, 3600),
        Limit(("inbox",), 8, 1), Limit(("inbox",), 16, 60), Limit(("inbox",), 20, 3600),
        Limit(("file",), 8, 1), Limit(("file",), 16, 60), Limit(("file",), 64, 3600),
        Limit(("export",), 8, 1), Limit(("export",), 16, 60), Limit(("export",), 20, 3600),
        Limit(("export_status",), 10, 1), Limit(("export_status",), 60, 60), Limit(("export_status",), 600, 3600))

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._challenges: dict[str, tuple[datetime, int]] = {}
        self._logins: dict[str, _Login] = {}
        self._sessions: dict[str, _Session] = {}
        #: Venditore, tipo e numero → la fattura che li ha già usati.
        self._issued: dict[str, SimulatedDocument] = {}
        self._repository = KsefRepository(settings, network, self._refused)
        self.exports = KsefExports(network, self._repository, self._refused, self._reference)
        self._answers: dict[str, Callable[[SimRequest, Plan], SimResponse]] = {
            "challenge": self._challenge, "certificates": self._certificates,
            "token": self._start, "auth": self._progress, "redeem": self._redeem,
            "refresh": self._refresh, "open": self._open, "send": self._send,
            "close": self._close, "status": self._status, "upo": self._upo,
            "inbox": lambda request, _plan: self._repository.listing(request),
            "file": lambda request, _plan: self._repository.file(request),
            "export": lambda request, plan: self.exports.order(request, self._context(request) or ANY_CONTEXT, plan),
            "export_status": lambda request, _plan: self.exports.state(request, self._context(request) or ANY_CONTEXT),
            "export_part": lambda request, _plan: self.exports.part(request)}

    # ── indirizzi, credenziali, errori ────────────────────────────────
    def route(self, request: SimRequest) -> str | None:
        return next((operation for method, route, operation in _ROUTES
                     if method == request.method and route.match(request) is not None), None)

    def begins(self, request: SimRequest, operation: str) -> bool:
        """Un invio comincia con la sessione; se ne porta altri, con ogni fattura."""
        if operation != "send":
            return operation == "open"
        session = self._sessions.get(request.segments[-2])
        return session is not None and session.invoices > 0

    def _context(self, request: SimRequest) -> str | None:
        """Il NIP dietro un token d'accesso valido."""
        scheme, value = request.credentials()
        found = re.match(r"SIM-KA(\d{10})-", value)
        good = found and scheme == "bearer" and self.token_is_valid(value, f"KA{found.group(1)}")
        return found.group(1) if found and good else None

    def authorized(self, request: SimRequest) -> bool:
        return self._context(request) is not None

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        now = self.network.now()
        if status == 401:
            return unauthenticated(now)
        if status == 403:
            return not_permitted(now)
        if status == 429:
            return too_many(message)
        return problem(status, "Not Found" if status == 404 else "Service Unavailable", message, now)

    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        if fault.name == "bad_credentials" and operation == "auth":
            return self._auth_state(self.network.now(), _failed("Nieprawidłowy token"))
        return super().refuse(fault, operation)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        return self._answers[operation](request, plan)

    def _refused(self, code: int, *details: str) -> SimResponse:
        return exception(code, self.network.now(), *details)

    # ── identificativi ────────────────────────────────────────────────
    def _reference(self, kind: str, bits: int | None = None) -> str:
        """``AAAAMMGG-XX-FA15E…``: 68 bit dopo il segno."""
        digits = f"{self.network.ids.draw() % (1 << 68) if bits is None else bits:017X}"
        return (f"{self.network.now():%Y%m%d}-{kind}-{HEX_MARK}{digits[:5]}-"
                f"{digits[5:15]}-{digits[15:]}")

    def _token_info(self, kind: str, seconds: int) -> dict[str, str]:
        token = self.issue_token(kind, seconds)
        until = token_expiry(token, kind)
        return {"token": token, "validUntil": until.isoformat() if until else ""}

    # ── autenticazione ────────────────────────────────────────────────
    def _challenge(self, request: SimRequest, plan: Plan) -> SimResponse:
        now = self.network.now()
        stamp = int(now.timestamp() * 1000)
        reference = self._reference("CR")
        keep(self._challenges, reference, (now, stamp))
        return json_response({"challenge": reference, "timestamp": now.isoformat(),
                              "timestampMs": stamp, "clientIp": "127.0.0.1"})

    def _certificates(self, request: SimRequest, plan: Plan) -> SimResponse:
        keys = ministry_keys()
        return json_response([{
            "certificate": keys.certificate, "certificateId": keys.certificate_id,
            "publicKeyId": keys.key_id, "validFrom": VALID_FROM.isoformat(),
            "validTo": VALID_TO.isoformat(),
            "usage": ["KsefTokenEncryption", "SymmetricKeyEncryption"]}])

    def _start(self, request: SimRequest, plan: Plan) -> SimResponse:
        fields, now = request.json_object(), self.network.now()
        if not fields:
            return self._refused(21001, "Treść żądania nie jest obiektem JSON.")
        issued, stamp = self._challenges.pop(str(fields.get("challenge")), (None, 0))
        if issued is None or now - issued > _CHALLENGE_LIFE:
            return self._refused(21111)
        if fields.get("publicKeyId") not in (None, ministry_keys().key_id):
            return self._refused(
                21470, f"Klucz o identyfikatorze {fields['publicKeyId']} nie jest wspierany.")
        context = fields.get("contextIdentifier")
        nip = str(context.get("value") or "") if isinstance(context, dict) else ""
        if not re.fullmatch(r"\d{10}", nip):
            return self._refused(21405, "contextIdentifier: wymagany NIP (10 cyfr).")
        login = _Login(self._reference("AU"), nip, now,
                       self._verdict(fields.get("encryptedToken"), stamp, nip))
        operation = self._token_info("KO", _OPERATION_SECONDS)
        keep(self._logins, operation["token"], login)
        return json_response({"referenceNumber": login.reference,
                              "authenticationToken": operation}, 202)

    def _verdict(self, sealed: Any, stamp: int, nip: str) -> tuple[int, str, list[str]]:
        opened = ministry_keys().open(sealed)
        if opened is None:
            return _failed("Nieprawidłowe szyfrowanie tokena")
        token, _, given = opened.decode("utf-8", "replace").rpartition("|")
        if given != str(stamp):
            return _failed("Nieprawidłowy czas tokena")
        if not self.accepts("api_key", token):
            return _failed("Nieprawidłowy token")
        if not self.accepts("company_id", nip):
            return _failed("Brak przypisanych uprawnień", code=415)
        return 200, "Uwierzytelnianie zakończone sukcesem", []

    def _login(self, request: SimRequest) -> _Login | None:
        """L'operazione dietro il token che ``/auth/ksef-token`` ha restituito."""
        _scheme, value = request.credentials()
        return self._logins.get(value) if self.token_is_valid(value, "KO") else None

    @staticmethod
    def _auth_state(started: datetime, verdict: tuple[int, str, list[str]]) -> SimResponse:
        code, text, details = verdict
        return json_response({
            "startDate": started.isoformat(),
            "authenticationMethodInfo": {
                "category": {"code": "Token", "rawCode": "Token", "displayName": "Token"},
                "code": "Token", "displayName": "Token KSeF"},
            "status": {"code": code, "description": text, "details": details or None}})

    def _progress(self, request: SimRequest, plan: Plan) -> SimResponse:
        login, reference = self._login(request), request.segments[-1]
        if login is None:
            return self.error(401, "")
        if login.reference != reference:
            return self._refused(21304, "Operacja uwierzytelniania o numerze referencyjnym "
                                        f"{reference} nie została znaleziona.")
        return self._auth_state(login.started, login.verdict)

    def _redeem(self, request: SimRequest, plan: Plan) -> SimResponse:
        login = self._login(request)
        if login is None:
            return self.error(401, "")
        if login.redeemed:
            return self._refused(21301, "Tokeny dla operacji uwierzytelniania "
                                        f"{login.reference} zostały już pobrane.")
        if login.verdict[0] != 200:
            return self._refused(21301, f"Status uwierzytelniania ({login.verdict[0]}) "
                                        "nie pozwala na pobranie tokenów.")
        login.redeemed = True
        return json_response({"accessToken": self._token_info(f"KA{login.nip}", _ACCESS_SECONDS),
                              "refreshToken": self._token_info(f"KR{login.nip}", _REFRESH_SECONDS)})

    def _refresh(self, request: SimRequest, plan: Plan) -> SimResponse:
        _scheme, value = request.credentials()
        found = re.match(r"SIM-KR(\d{10})-", value)
        if found is None or not self.token_is_valid(value, f"KR{found.group(1)}"):
            return self.error(401, "")
        return json_response(
            {"accessToken": self._token_info(f"KA{found.group(1)}", _ACCESS_SECONDS)})

    # ── la sessione ───────────────────────────────────────────────────
    def _open(self, request: SimRequest, plan: Plan) -> SimResponse:
        fields, now = request.json_object(), self.network.now()
        form = fields.get("formCode")
        if not isinstance(form, dict) or form.get("systemCode") not in ("FA (2)", "FA (3)"):
            return self._refused(21405, "formCode: nieobsługiwany schemat faktury.")
        opened = read_encryption(fields.get("encryption"), self._refused)
        if isinstance(opened, SimResponse):
            return opened
        key, iv = opened
        step = _NOMINAL if plan.step is None else min(int(plan.step.total_seconds()), _NOMINAL - 1)
        bits = pack_fields({"step": step, "nonce": self.network.ids.draw() % (1 << 52)}, _SESSION_BITS)
        session = _Session(self._reference("SO", bits), self._context(request) or ANY_CONTEXT, key, iv, now)
        keep(self._sessions, session.reference, session)
        return json_response({"referenceNumber": session.reference,
                              "validUntil": (now + _SESSION_LIFE).isoformat()}, 201)

    def _session(self, request: SimRequest) -> _Session | SimResponse:
        """La sessione aperta di chi chiede, oppure perché non si può usare."""
        reference = request.segments[-2]
        session = self._sessions.get(reference)
        if session is None or session.nip != self._context(request):
            return self._refused(21173, f"Sesja o numerze referencyjnym {reference} "
                                        "nie została odnaleziona.")
        if session.closed or self.network.now() - session.opened > _SESSION_LIFE:
            wanted = "wysyłkę faktur" if request.path.rstrip("/").endswith("invoices") \
                else "jej zamknięcie"
            return self._refused(21180, f"Status sesji {SESSION_CLOSED} uniemożliwia {wanted}.")
        return session

    def _close(self, request: SimRequest, plan: Plan) -> SimResponse:
        session = self._session(request)
        if isinstance(session, SimResponse):
            return session
        session.closed = True
        return SimResponse(204)

    # ── una fattura ───────────────────────────────────────────────────
    def _send(self, request: SimRequest, plan: Plan) -> SimResponse:
        session = self._session(request)
        if isinstance(session, SimResponse):
            return session
        if session.invoices >= _MAX_INVOICES:
            return self._refused(
                21155, f"Sesja o numerze referencyjnym {session.reference} osiągnęła dozwolony "
                       f"limit liczby faktur {_MAX_INVOICES}.")
        fields = request.json_object()
        sealed = decode_base64(fields.get("encryptedInvoiceContent"))
        if sealed is None:
            return self._refused(21405, "encryptedInvoiceContent: wymagana treść w Base64.")
        if fields.get("encryptedInvoiceSize") != len(sealed):
            return self._refused(21402, "Długość treści nie zgadza się z rozmiarem pliku.")
        if fields.get("encryptedInvoiceHash") != sha256_base64(sealed):
            return self._refused(21403, "Skrót treści nie zgadza się ze skrótem pliku.")
        document = self._accept(session, sealed, fields, plan)
        return json_response({"referenceNumber": document.key.partition("/")[2]}, 202)

    def _accept(self, session: _Session, sealed: bytes, fields: dict[str, Any],
                plan: Plan) -> SimulatedDocument:
        """Prende in carico la fattura: l'esito si saprà dallo stato."""
        content = aes_open(sealed, session.key, session.iv) if session.key else None
        faktura = read_faktura(content or b"")
        code, original = self._judge(session, content, faktura, fields)
        if code:
            plan = replace(plan, outcome=f"rejected:{code}")
        submission = self.network.submit(content or b"", filename="faktura.xml", plan=plan,
                                         standard="ksef", country="PL")
        session.invoices += 1
        refused = submission.scenario == "rejected"
        values = {"scenario": SCENARIO_ORDER.index(submission.scenario),
                  "started": int(submission.submitted_at.timestamp()),
                  "code": invoice_code(tuple(f.code for f in submission.blocking)) if refused else 0,
                  "ordinal": session.invoices}
        bits = pack_fields({**values, "check": _check(session.reference, values)}, _INVOICE_BITS)
        document = self.network.remember(
            f"{session.reference}/{self._reference('EE', bits)}", submission, plan,
            ordinal=session.invoices, faktura=faktura, original=original,
            nip=faktura.seller if faktura else session.nip,
            offline=bool(fields.get("offlineMode")))
        if faktura is not None and not refused:
            keep(self._issued, faktura.identity, document)
        return document

    def _judge(self, session: _Session, content: bytes | None, faktura: Faktura | None,
               fields: dict[str, Any]) -> tuple[int, str]:
        """Il primo controllo che la fattura non passa, e quale fattura ripete."""
        if session.key is None or content is None:
            return (405 if session.key is None else 435), ""
        if (faktura is None or fields.get("invoiceSize") != len(content)
                or fields.get("invoiceHash") != sha256_base64(content)):
            return 430, ""
        if session.nip != ANY_CONTEXT and faktura.seller != session.nip:
            return 410, ""
        twin = self._issued.get(faktura.identity)
        if twin is not None:
            return 440, twin.key
        late = faktura.issued is not None and faktura.issued > fiscal_day(self.network.now())
        return (450 if late else 0), ""

    # ── ciò che arriva ────────────────────────────────────────────────
    @property
    def arrivals(self) -> Arrivals:
        return self._repository.arrivals

    def receive(self, content: bytes, filename: str, at: datetime | None) -> SimulatedArrival:
        if read_faktura(content) is None:
            raise ProviderConfigError("KSeF: arrivano solo fatture nel formato polacco, FA(2) o FA(3).")
        return super().receive(content, filename, at)

    # ── stato e UPO ───────────────────────────────────────────────────
    def _document(self, request: SimRequest, position: int) -> SimulatedDocument | None:
        """La fattura di un riferimento, anche mandata da un altro processo."""
        session, invoice = request.segments[position - 2], request.segments[position]
        key = f"{session}/{invoice}"
        found = self.network.find(key)
        first, second = _REFERENCE.match(session), _REFERENCE.match(invoice)
        if found is not None or first is None or second is None:
            return found
        opened = unpack_fields(int("".join(first.groups()), 16), _SESSION_BITS)
        values = unpack_fields(int("".join(second.groups()), 16), _INVOICE_BITS)
        if not hmac.compare_digest(bytes([values["check"]]), bytes([_check(session, values)])):
            return None
        step = None if opened["step"] == _NOMINAL else timedelta(seconds=opened["step"])
        seed = int.from_bytes(hashlib.sha256(key.encode()).digest()[:6], "big")
        document = self.network.find(key, MockToken(
            workflow="ksef", scenario=SCENARIO_ORDER[values["scenario"]], step=step,
            submitted_at=datetime.fromtimestamp(values["started"], self.network.now().tzinfo),
            seed=base36(seed), codes=(str(values["code"]),) if values["code"] else ()))
        if document is not None:
            document.notes.update(ordinal=values["ordinal"], nip=self._context(request))
        return document

    def _status(self, request: SimRequest, plan: Plan) -> SimResponse:
        document = self._document(request, -1)
        if document is None:
            return self._refused(21173, f"Sesja o numerze referencyjnym {request.segments[-3]} "
                                        "nie została odnaleziona.")
        return json_response(self._told(document, self.network.read(document)[-1]))

    def search(self, request: SimRequest) -> SimResponse:
        """Le fatture di una sessione, a pagine: solo quelle passate da questo filo."""
        reference = request.segments[-2]
        session = self._sessions.get(reference)
        if session is None or session.nip != self._context(request):
            return self._refused(21173, f"Sesja o numerze referencyjnym {reference} "
                                        "nie została odnaleziona.")
        size = request.query.get("pageSize", "10")
        page = request.header("x-continuation-token").removeprefix(TEXT_MARK) or "0"
        if not size.isdigit() or not 10 <= int(size) <= 1000 or not page.isdigit():
            return self._refused(21405, "pageSize: od 10 do 1000.")
        found = [d for d in self.network.documents.values() if d.key.startswith(f"{reference}/")]
        start, end = int(page), int(page) + int(size)
        return json_response({
            "continuationToken": f"{TEXT_MARK}{end}" if end < len(found) else None,
            "invoices": [self._told(document, self.network.events(document)[-1])
                         for document in found[start:end]]})

    def _told(self, document: SimulatedDocument, event: MockEvent) -> dict[str, Any]:
        """Una fattura come la raccontano lo stato e l'elenco."""
        notes = document.notes
        code = _CODES.get(event.key) or invoice_code(
            tuple(f.code for f in document.submission.blocking))
        faktura: Faktura | None = notes.get("faktura")
        accepted = code == 200
        stored = event.at + timedelta(seconds=1)
        return {
            "ordinalNumber": notes.get("ordinal", 1),
            "invoiceNumber": faktura.number if faktura else None,
            "ksefNumber": ksef_number(document) if accepted else None,
            "referenceNumber": document.key.partition("/")[2],
            "invoiceHash": sha256_base64(document.content),
            "acquisitionDate": event.at.isoformat() if accepted else None,
            "invoicingDate": document.submission.submitted_at.isoformat(),
            "permanentStorageDate": stored.isoformat() if accepted and stored < self.network.now()
            else None,
            "invoicingMode": "Offline" if notes.get("offline") else "Online",
            "status": self._invoice_state(document, code)}

    def _invoice_state(self, document: SimulatedDocument, code: int) -> dict[str, Any]:
        state: dict[str, Any] = {"code": code, "description": INVOICE_STATUS[code], "details": None}
        original = self.network.documents.get(document.notes.get("original") or "")
        if code == 440 and original is not None:
            session, number = original.key.partition("/")[0], ksef_number(original)
            state["details"] = [f"Duplikat faktury. Faktura o numerze KSeF: {number} została już "
                                f"prawidłowo przesłana do systemu w sesji: {session}"]
            state["extensions"] = {"originalSessionReferenceNumber": session,
                                   "originalKsefNumber": number}
        return state

    def _upo(self, request: SimRequest, plan: Plan) -> SimResponse:
        document = self._document(request, -2)
        if document is None or self.network.events(document)[-1].key != "OK":
            return self._refused(21405, "UPO nie jest dostępne dla wskazanej faktury.")
        if document.notes.get("faktura") is None:
            return self._refused(21405, "Simulator: l'UPO cita il file, e lo dà solo il filo che "
                                        "l'ha ricevuto.")
        content = write_upo(document, self.network.events(document)[-1].at)
        return xml_response(content, mime="application/xml").with_headers(
            x_ms_meta_hash=sha256_base64(content))
