"""L'ambiente di mock: una rete finta che si comporta come quelle vere.

    from einvoice.mock import MockEnvironment

    env = MockEnvironment()
    run = env.simulate(invoice)                     # il percorso intero
    run.state                                       # delivered / rejected / …
    [e.native_status for e in run.events]           # i passi, coi nomi della rete
    run.findings                                    # le regole non rispettate
    run.receipts                                    # le ricevute, da leggere

Tre cose lo distinguono da un trasporto che risponde sempre «consegnata».

**Applica le regole.** Prima di decidere cosa succede, rilegge il file con le
regole della rete a cui è destinato: i controlli di SdI coi loro codici, EN
16931 e Peppol, i profili nazionali. Un documento sbagliato viene scartato col
codice che la rete vera userebbe, e lo si scopre qui invece che in produzione.

**Segue il percorso del paese.** Trenta paesi, dieci percorsi: SdI fra privati
e verso la pubblica amministrazione, Peppol, KSeF, Chorus Pro e le piattaforme
francesi, FACe, e-Factura, myDATA, il reporting ungherese. Ognuno coi suoi
passi, i suoi tempi e i suoi esiti (:mod:`einvoice.mock.workflows`).

**Non ha bisogno di ricordare.** L'identificativo che restituisce contiene il
percorso, lo scenario e l'istante di partenza: lo stato di un documento si
ricalcola da quello e dall'ora, in qualunque processo. Un'applicazione con più
worker, o riavviata fra l'invio e il controllo, ottiene la stessa risposta —
è il motivo per cui si può usare come ambiente di prova di un prodotto, non
solo dentro un test.

**Il tempo.** Di norma tutto accade subito: l'invio restituisce già l'esito
finale. Con ``step`` i passi si distanziano (qualche secondo, per vedere una
fattura passare da «inviata» a «consegnata»); con ``step=None`` valgono i tempi
nominali della rete, e con un :class:`MockClock` il tempo lo fa scorrere chi
prova: quindici giorni per una decorrenza dei termini passano in una riga.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ..enums import InvoiceState
from ..errors import EInvoiceError, ProviderConfigError, ProviderError
from ..formats.base import RenderedDocument
from ..lifecycle import Lifecycle, Notification
from ..models import Invoice
from ..sdi_codes import describe_sdi_error
from ..transport.base import STATUS_ERROR, STATUS_UNKNOWN, SubmissionResult, TransportStatus
from .model import Finding, MockArtifact, MockEvent
from .rules import check_network_rules, read_en16931
from .sdi import (
    SdiFile,
    SdiRegistry,
    build_receipt,
    check_sdi_file,
    sdi_identifier,
)
from .workflows import SCENARIOS, WORKFLOWS, Step, Workflow, workflow_for

__all__ = [
    "MockClock",
    "MockEnvironment",
    "MockRun",
    "MockSubmission",
    "default_environment",
    "is_mock_id",
]

#: Il prefisso degli identificativi che questo ambiente restituisce.
TOKEN_PREFIX = "mk1"
#: La lunghezza massima dell'identificativo: sta in una colonna da 120.
TOKEN_MAX = 120
_SEP = "~"
#: L'ordine è parte del formato dell'identificativo: si aggiunge in coda, non
#: si riordina e non si toglie.
_WORKFLOW_ORDER = ("sdi.b2b", "sdi.pa", "peppol", "ksef", "chorus", "fr.pdp", "face",
                   "efactura", "mydata", "rtir")
_SCENARIO_ORDER = tuple(SCENARIOS)
_NOMINAL = "n"
#: «Non detto»: distinto da ``None``, che per ``step`` vuol dire «tempi nominali».
_UNSET: Any = object()
_MARKER = re.compile(rb"\[mock:([a-z_]+(?::[0-9A-Za-z.,\-]+)?)\]")
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"

#: Come ogni rete chiama l'identificativo che assegna al documento.
_NETWORK_ID_LABEL = {
    "sdi.b2b": "IdentificativoSdI", "sdi.pa": "IdentificativoSdI",
    "peppol": "AS4 message id", "ksef": "Numer KSeF", "chorus": "Numéro de flux",
    "fr.pdp": "Identifiant de dépôt", "face": "Número de registro",
    "efactura": "index_incarcare", "mydata": "MARK", "rtir": "transactionId",
}


def _b36(number: int) -> str:
    if number == 0:
        return "0"
    out = ""
    while number:
        number, digit = divmod(number, 36)
        out = _B36[digit] + out
    return out


def is_mock_id(value: str | None) -> bool:
    """Se un identificativo è stato emesso da un ambiente di mock."""
    return bool(value) and str(value).startswith(TOKEN_PREFIX + _SEP)


class MockClock:
    """Un orologio che va avanti solo quando glielo si dice."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime.now(UTC)
        if self._now.tzinfo is None:
            self._now = self._now.replace(tzinfo=UTC)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta | None = None, **kwargs: float) -> datetime:
        """Fa passare del tempo: ``advance(days=15)``."""
        self._now += (delta or timedelta()) + timedelta(**kwargs)
        return self._now

    def set(self, moment: datetime) -> datetime:
        self._now = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
        return self._now


def _parse_scenario(value: str | None) -> tuple[str, list[str]]:
    """``"rejected:00404,00422"`` → ``("rejected", ["00404", "00422"])``."""
    text = (value or "auto").strip()
    name, _, codes = text.partition(":")
    return name.strip().lower() or "auto", [c for c in re.split(r"[,.]", codes) if c]


def _network_id(workflow: str, seed: str, when: datetime, extra: str) -> str:
    """L'identificativo che la rete assegnerebbe, in una forma che la ricorda
    e che si riconosce come simulata."""
    number = int(seed, 36)
    if workflow.startswith("sdi"):
        return "9" + str(number % 10 ** 11).zfill(11)
    if workflow == "ksef":
        tail = f"{number:012X}"[-10:]
        return f"{(extra or '0000000000')[:10]}-{when:%Y%m%d}-MOCK{tail[:8]}-{tail[8:]}"
    if workflow == "efactura":
        return "9" + str(number % 10 ** 9).zfill(9)
    if workflow == "mydata":
        return "9" + str(number % 10 ** 14).zfill(14)
    if workflow == "rtir":
        return ("MOCK" + seed.upper()).ljust(30, "0")[:30]
    if workflow == "peppol":
        return f"mock-{uuid.uuid5(uuid.NAMESPACE_URL, seed)}"
    return f"MOCK-{number % 10 ** 10:010d}"


@dataclass
class MockSubmission:
    """Un documento affidato alla rete simulata."""

    provider_id: str
    workflow: Workflow
    #: Lo scenario eseguito, e quello che era stato chiesto.
    scenario: str
    requested: str
    submitted_at: datetime
    #: La distanza fra un passo e l'altro; ``None`` = i tempi nominali della rete.
    step: timedelta | None
    network_id: str
    filename: str
    recipient_code: str = ""
    recipient_name: str = ""
    findings: list[Finding] = field(default_factory=list)
    standard: str = ""
    country: str = ""
    #: Il file, quando l'ambiente lo ha ancora (serve alle ricevute SdI).
    content: bytes | None = None
    #: ``(numero, anno)`` della fattura, per il riferimento nelle ricevute.
    document: tuple[str, int] | None = None

    @property
    def network_id_label(self) -> str:
        return _NETWORK_ID_LABEL.get(self.workflow.key, "id")

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.blocking]

    def timeline(self) -> list[tuple[Step, datetime]]:
        """Tutti i passi dello scenario, con l'istante in cui accadono."""
        out: list[tuple[Step, datetime]] = []
        moment = self.submitted_at
        for index, step in enumerate(self.workflow.steps_for(self.scenario)):
            if index:
                moment += self.step if self.step is not None else step.after
            out.append((step, moment))
        return out

    def _artifact(self, step: Step, at: datetime, position: int) -> MockArtifact | None:
        if self.workflow.network == "sdi" and self.workflow.key.startswith("sdi"):
            if step.receipt is None or self.content is None:
                return None
            return build_receipt(
                step.receipt, flow="pa" if self.workflow.key == "sdi.pa" else "b2b",
                sdi_id=self.network_id, invoice_filename=self.filename, content=self.content,
                received_at=self.submitted_at, event_at=at,
                recipient_code=self.recipient_code or "0000000",
                recipient_name=self.recipient_name,
                findings=self.blocking, positive=step.positive, document=self.document,
                progressive=position,
                reason=None if step.positive else (
                    "Fattura rifiutata dall'amministrazione (scenario di mock)."
                    if step.receipt == "NE" else None),
            )
        if step.notification is None:
            return None
        payload = {
            "mock": True,
            "note": "Riepilogo dell'ambiente di mock einvoice: non è il formato della rete.",
            "workflow": self.workflow.key,
            "step": step.key,
            "native_status": step.native,
            "status": step.status,
            "at": at.isoformat(),
            "document": self.filename,
            self.network_id_label: self.network_id,
            "findings": [f.to_dict() for f in self.findings] if not step.positive else [],
        }
        return MockArtifact(
            name=f"{self.filename.rsplit('.', 1)[0]}_{step.key}_{position:03d}.json",
            kind=step.receipt or step.key, mime="application/json",
            content=json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))

    def events(self, now: datetime | None = None) -> list[MockEvent]:
        """I passi già accaduti a ``now`` (tutti, se ``now`` è ``None``)."""
        timeline = self.timeline()
        out: list[MockEvent] = []
        for position, (step, at) in enumerate(timeline, start=1):
            if now is not None and at > now:
                break
            message = step.message
            if not step.positive and self.blocking and step.notification is not None \
                    and step.receipt != "NE":
                message = f"{message} {self.blocking[0]}"
            notification = None
            if step.notification is not None:
                notification = Notification(
                    type=step.notification, positive=step.positive, sdi_id=self.network_id,
                    message=message, at=at,
                    raw={"mock": True, "workflow": self.workflow.key, "step": step.key,
                         "native_status": step.native,
                         "errors": [f.to_dict() for f in self.blocking]
                         if not step.positive else []})
            out.append(MockEvent(
                key=step.key, at=at, status=step.status, native_status=step.native,
                message=message, notification=notification,
                artifact=self._artifact(step, at, position),
                final=position == len(timeline) and self.scenario != "stuck"))
        return out

    def to_dict(self, now: datetime | None = None) -> dict:
        events = self.events(now)
        return {
            "mock": True,
            "provider_id": self.provider_id,
            "workflow": self.workflow.key,
            "network": self.workflow.network,
            "scenario": self.scenario,
            "scenario_requested": self.requested,
            "submitted_at": self.submitted_at.isoformat(),
            "network_id": self.network_id,
            "network_id_label": self.network_id_label,
            "filename": self.filename,
            "findings": [f.to_dict() for f in self.findings],
            "events": [e.to_dict() for e in events],
            "final": bool(events and events[-1].final),
        }


@dataclass
class MockRun:
    """Il percorso intero di un documento, dall'emissione all'ultimo esito."""

    submission: MockSubmission | None
    events: list[MockEvent]
    lifecycle: Lifecycle
    rendered: RenderedDocument | None = None
    findings: list[Finding] = field(default_factory=list)

    @property
    def state(self) -> InvoiceState:
        return self.lifecycle.state

    @property
    def receipts(self) -> list[MockArtifact]:
        return [e.artifact for e in self.events if e.artifact is not None]

    @property
    def accepted(self) -> bool:
        """La rete ha preso il documento: non è stato scartato né è fallito."""
        return self.state not in (InvoiceState.REJECTED, InvoiceState.FAILED) or any(
            e.notification is not None and e.notification.type.value == "delivered"
            for e in self.events)

    def to_dict(self) -> dict:
        return {
            "state": self.state.value,
            "workflow": self.submission.workflow.key if self.submission else None,
            "scenario": self.submission.scenario if self.submission else None,
            "findings": [f.to_dict() for f in self.findings],
            "events": [e.to_dict() for e in self.events],
            "trail": self.lifecycle.audit_trail(),
        }


class MockEnvironment:
    """Una rete di fatturazione elettronica simulata.

    :param clock: da dove prendere l'ora. Un :class:`MockClock` per farla
        scorrere a mano; di norma l'orologio vero.
    :param step: la distanza fra un passo e l'altro, in secondi o come
        ``timedelta``. ``0`` (predefinito) = tutto subito; ``None`` = i tempi
        nominali della rete.
    :param scenario: lo scenario quando nessuno ne chiede uno. ``"auto"`` è ciò
        che la rete farebbe con quel documento.
    :param enforce_rules: un documento che viola le regole viene scartato
        qualunque scenario sia stato chiesto. Spegnerlo serve solo a provare un
        esito su un documento che si sa sbagliato.
    :param strict_formats: rifiuta un documento EN 16931 dove la rete vera
        pretende un formato nazionale che questo pacchetto non produce.
    :param strict_scenarios: solleva se lo scenario chiesto non esiste sulla
        rete, invece di ripiegare sul più vicino.
    :param remember: quanti invii tenere in memoria (col loro file). Oltre, i
        più vecchi si dimenticano: lo stato di un documento si ricalcola
        comunque dal suo identificativo, e un processo che gira per mesi non
        deve crescere a ogni fattura di prova.
    """

    def __init__(self, *, clock: Callable[[], datetime] | None = None,
                 step: timedelta | float | None = 0, scenario: str = "auto",
                 enforce_rules: bool = True, strict_formats: bool = False,
                 strict_scenarios: bool = False, remember: int = 1000) -> None:
        self.clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self.step = self._step(step)
        self.scenario = scenario
        self.enforce_rules = enforce_rules
        self.strict_formats = strict_formats
        self.strict_scenarios = strict_scenarios
        self.remember = max(0, remember)
        #: La memoria di SdI: nomi file e fatture già visti, anagrafiche.
        self.registry = SdiRegistry()
        #: Gli identificativi Peppol che devono risultare non registrati.
        self.unknown_participants: set[str] = set()
        self.submissions: dict[str, MockSubmission] = {}
        self._seen: set[tuple] = set()
        self._next: list[str] = []

    # ── tempo ─────────────────────────────────────────────────────────
    @staticmethod
    def _step(value: timedelta | float | None) -> timedelta | None:
        if value is None or isinstance(value, timedelta):
            return value
        return timedelta(seconds=float(value))

    def now(self) -> datetime:
        return self.clock()

    def _transmit_today(self, renderer: Any) -> None:
        """A FatturaPA renderer writes for the schema of the day it transmits:
        in the simulation that day is the simulated clock's, not the
        computer's, so a run set in February 2027 writes — and checks — the
        file SdI would receive then. A schema or a date the caller chose stays."""
        if (getattr(renderer, "standard", None) == "fatturapa"
                and getattr(renderer, "schema", None) is None
                and getattr(renderer, "transmission_date", None) is None):
            renderer.transmission_date = self.now().date()

    def advance(self, delta: timedelta | None = None, **kwargs: float) -> datetime:
        """Fa scorrere l'orologio simulato."""
        advance = getattr(self.clock, "advance", None)
        if advance is None:
            raise ProviderConfigError(
                "advance() vale solo con un orologio simulato: MockEnvironment(clock=MockClock())")
        return advance(delta, **kwargs)

    # ── configurazione ────────────────────────────────────────────────
    def next_scenario(self, *scenarios: str) -> None:
        """Gli scenari dei prossimi invii, uno per invio, nell'ordine dato."""
        for scenario in scenarios:
            _parse_scenario(scenario)
            self._next.append(scenario)

    def reset(self) -> None:
        """Dimentica tutto ciò che è stato trasmesso."""
        self.registry.reset()
        self.submissions.clear()
        self._seen.clear()
        self._next.clear()

    # ── regole ────────────────────────────────────────────────────────
    def check(self, rendered: RenderedDocument, *, country: str | None = None,
              b2g: bool = False) -> list[Finding]:
        """Le regole che la rete applicherebbe, senza trasmettere niente.

        Non lascia traccia: lo stesso documento si può controllare e poi
        inviare senza risultare un duplicato.
        """
        if (rendered.standard or "").lower() == "fatturapa":
            return list(check_sdi_file(rendered.content, filename=rendered.filename,
                                       received_on=self.now().date(),
                                       registry=self.registry, record=False).findings)
        en = read_en16931(rendered.content)
        country = country or (en.seller.country if en else None)
        workflow = workflow_for(country, b2g=b2g, standard=rendered.standard)
        return check_network_rules(rendered.content, rendered.standard, workflow,
                                   country=country, b2g=b2g,
                                   strict_formats=self.strict_formats)

    # ── invio ─────────────────────────────────────────────────────────
    def submit(self, rendered: RenderedDocument, invoice: object = None, *,
               country: str | None = None, b2g: bool | None = None,
               scenario: str | None = None,
               step: Any = _UNSET) -> MockSubmission:
        """Affida un documento alla rete simulata.

        :raises ProviderError: nello scenario ``timeout``, come farebbe un
            canale che non risponde.
        """
        now = self.now()
        content = rendered.content
        standard = (rendered.standard or "").lower()
        marker = _MARKER.search(content)
        requested = scenario or (self._next.pop(0) if self._next else None) or (
            marker.group(1).decode("ascii") if marker else None) or self.scenario
        name, forced = _parse_scenario(requested)
        if name not in SCENARIOS:
            raise ProviderConfigError(
                f"Scenario di mock sconosciuto: {name!r}. Disponibili: {', '.join(SCENARIOS)}")
        if name == "timeout":
            raise ProviderError("Mock: il canale non ha risposto (timeout simulato).",
                                status=STATUS_ERROR, raw={"mock": True, "scenario": "timeout"})

        sdi: SdiFile | None = None
        seller_id, document, key = "", None, None
        recipient_code, recipient_name = "", ""
        if standard == "fatturapa":
            sdi = check_sdi_file(content, filename=rendered.filename, received_on=now.date(),
                                 registry=self.registry, record=False)
            workflow = WORKFLOWS["sdi.pa" if sdi.public_administration else "sdi.b2b"]
            findings = list(sdi.findings)
            country = country or sdi.seller_country
            seller_id = sdi.seller_id
            recipient_code, recipient_name = sdi.recipient_code, sdi.recipient_name
            if sdi.documents:
                _type, issued, number = sdi.documents[0]
                document = (number, issued.year if issued else now.year)
        else:
            en = read_en16931(content)
            if country is None and isinstance(invoice, Invoice):
                country = invoice.seller.country_code
            country = country or (en.seller.country if en else None)
            workflow = workflow_for(country, b2g=bool(b2g), standard=standard)
            findings = check_network_rules(content, standard, workflow, country=country,
                                           b2g=bool(b2g), strict_formats=self.strict_formats)
            if en is not None:
                seller_id = en.seller.vat_id or en.seller.legal_id or ""
                recipient_code = en.buyer.endpoint or ""
                recipient_name = en.buyer.name or ""
                stamp = en.issue_date or ""
                year = int(stamp[:4]) if stamp[:4].isdigit() else now.year
                document = (en.number or "", year)
                key = (workflow.network, seller_id, (en.number or "").upper(), year,
                       en.credit_note)
                if key in self._seen and workflow.model != "interchange":
                    findings.append(Finding(
                        code="MOCK-DUPLICATE", rule_set="mock",
                        message=f"Documento «{en.number}» del {year} già trasmesso da questo "
                                "emittente.",
                        hint="Se è lo stesso documento non va ritrasmesso; se è un altro, "
                             "cambiare il numero."))

        resolved = self._resolve(name, forced, workflow, findings, sdi, recipient_code)

        seed = _b36(int.from_bytes(hashlib.sha256(
            rendered.filename.encode("utf-8") + b"\0" + content).digest()[:6], "big"))
        pace = self.step if step is _UNSET else self._step(step)
        extra = "".join(ch for ch in seller_id if ch.isdigit())[:10] if workflow.key == "ksef" else ""
        submission = MockSubmission(
            provider_id="", workflow=workflow, scenario=resolved, requested=requested,
            submitted_at=now.replace(microsecond=0), step=pace,
            network_id=(sdi_identifier(content, rendered.filename) if sdi is not None
                        else _network_id(workflow.key, seed, now, extra)),
            filename=rendered.filename, recipient_code=recipient_code,
            recipient_name=recipient_name, findings=findings, standard=standard,
            country=(country or "").upper(), content=content, document=document)
        submission.provider_id = self._token(submission, seed, extra)
        self.submissions[submission.provider_id] = submission
        while len(self.submissions) > self.remember:
            del self.submissions[next(iter(self.submissions))]

        # Un documento che la rete ha preso resta in memoria: il secondo invio
        # è un duplicato. Uno scartato no — si corregge e si rimanda.
        if resolved not in ("rejected", "error") and self.workflow_accepts(submission):
            if sdi is not None:
                self.registry.filenames.add(rendered.filename.lower())
                self.registry.documents.update(sdi.keys)
            elif key is not None:
                self._seen.add(key)
        return submission

    @staticmethod
    def workflow_accepts(submission: MockSubmission) -> bool:
        steps = submission.workflow.steps_for(submission.scenario)
        return bool(steps) and steps[0].status != STATUS_ERROR

    def _resolve(self, name: str, forced: list[str], workflow: Workflow,
                 findings: list[Finding], sdi: SdiFile | None, recipient: str) -> str:
        is_sdi = sdi is not None

        def force(code: str, message: str) -> None:
            info = describe_sdi_error(code) if is_sdi else None
            findings.append(Finding(
                code=code, message=info.description if info else message,
                hint=info.hint if info else "", rule_set="sdi" if is_sdi else "mock"))

        if name == "duplicate" and workflow.resolve("duplicate") == "rejected":
            force("00404" if is_sdi else "MOCK-DUPLICATE", "Documento già trasmesso.")
        elif name == "unknown_recipient" and workflow.resolve(name) == "rejected":
            force("00311" if is_sdi else "MOCK-UNKNOWN-RECIPIENT",
                  "Il destinatario non esiste sulla rete.")
        elif name == "rejected":
            for code in forced or ([] if any(f.blocking for f in findings) else [
                    "00200" if is_sdi else "MOCK-REJECTED"]):
                force(code, "Scarto simulato su richiesta.")

        blocking = any(f.blocking for f in findings)
        if blocking and "rejected" in workflow.scenarios and (
                self.enforce_rules or name in ("rejected", "duplicate", "unknown_recipient")):
            return "rejected"
        if name == "auto":
            if is_sdi and sdi is not None and (
                    not sdi.has_delivery_channel
                    or recipient in self.registry.unreachable_recipient_codes):
                return "not_delivered"
            if workflow.key == "peppol" and recipient and recipient in self.unknown_participants:
                return "unknown_recipient"
            return workflow.default
        return workflow.resolve(name, strict=self.strict_scenarios)

    # ── l'identificativo ──────────────────────────────────────────────
    def _token(self, s: MockSubmission, seed: str, extra: str) -> str:
        codes = [f.code for f in s.blocking]
        step = _NOMINAL if s.step is None else _b36(int(s.step.total_seconds()))
        filename = s.filename if re.fullmatch(r"[A-Za-z0-9._\-]{1,60}", s.filename) else ""
        recipient = s.recipient_code if re.fullmatch(r"[A-Za-z0-9:.\-]{0,20}",
                                                     s.recipient_code) else ""
        while True:
            body = _SEP.join((
                TOKEN_PREFIX, str(_WORKFLOW_ORDER.index(s.workflow.key)),
                str(_SCENARIO_ORDER.index(s.scenario)),
                _b36(int(s.submitted_at.timestamp())), step, seed, extra, recipient,
                ".".join(codes), filename))
            token = body + _SEP + hashlib.sha1(body.encode("ascii")).hexdigest()[:4]
            if len(token) <= TOKEN_MAX:
                return token
            # Non ci sta: si accorcia ciò che si può ricostruire peggio per ultimo.
            if len(codes) > 1:
                codes.pop()
            elif filename:
                filename = ""
            else:
                codes.clear()
                recipient = ""

    def submission(self, provider_id: str, *, content: bytes | None = None) -> MockSubmission:
        """Il documento dietro un identificativo, anche in un altro processo.

        Dalla memoria quando c'è; altrimenti ricostruito dall'identificativo,
        che porta con sé percorso, scenario e istante. Ricostruito, non ha il
        file né il testo completo dei rilievi: per riavere le ricevute SdI
        basta ripassare il file in ``content``.

        :raises ProviderConfigError: l'identificativo non è di un ambiente di
            mock, o è stato alterato.
        """
        known = self.submissions.get(provider_id)
        if known is not None:
            if content is not None and known.content is None:
                known.content = content
            return known
        parts = (provider_id or "").split(_SEP)
        if len(parts) != 11 or parts[0] != TOKEN_PREFIX:
            raise ProviderConfigError(
                f"{provider_id!r} non è un identificativo dell'ambiente di mock.")
        body, checksum = _SEP.join(parts[:-1]), parts[-1]
        if hashlib.sha1(body.encode("utf-8", "replace")).hexdigest()[:4] != checksum:
            raise ProviderConfigError(
                f"Identificativo di mock alterato o troncato: {provider_id!r}.")
        _prefix, wf, sc, t0, step, seed, extra, recipient, codes, filename, _chk = parts
        try:
            workflow = WORKFLOWS[_WORKFLOW_ORDER[int(wf)]]
            scenario = _SCENARIO_ORDER[int(sc)]
            submitted = datetime.fromtimestamp(int(t0, 36), UTC)
            pace = None if step == _NOMINAL else timedelta(seconds=int(step, 36))
        except (ValueError, IndexError) as exc:
            raise ProviderConfigError(
                f"Identificativo di mock non leggibile: {provider_id!r}.") from exc
        is_sdi = workflow.key.startswith("sdi")
        findings = []
        for code in (c for c in codes.split(".") if c):
            info = describe_sdi_error(code) if is_sdi else None
            findings.append(Finding(
                code=code, message=info.description if info else "Regola non rispettata.",
                hint=info.hint if info else "", rule_set="sdi" if is_sdi else "mock"))
        restored = MockSubmission(
            provider_id=provider_id, workflow=workflow, scenario=scenario, requested=scenario,
            submitted_at=submitted, step=pace,
            network_id=_network_id(workflow.key, seed, submitted, extra),
            filename=filename or "documento.xml", recipient_code=recipient,
            findings=findings, content=content)
        if content is not None and is_sdi:
            # Col file in mano si ritrova ciò che l'identificativo non porta — il
            # nome del destinatario, numero e anno della fattura — e le ricevute
            # tornano identiche a quelle del processo che ha fatto l'invio.
            read = check_sdi_file(content, received_on=submitted.date(), record=False)
            restored.recipient_name = read.recipient_name
            restored.recipient_code = restored.recipient_code or read.recipient_code
            if read.documents:
                _type, issued, number = read.documents[0]
                restored.document = (number, issued.year if issued else submitted.year)
        return restored

    # ── lettura ───────────────────────────────────────────────────────
    def events(self, provider_id: str, *, now: datetime | None = None,
               content: bytes | None = None) -> list[MockEvent]:
        """I passi accaduti finora."""
        return self.submission(provider_id, content=content).events(now or self.now())

    def notifications(self, provider_id: str, *, now: datetime | None = None) -> list[Notification]:
        """Le notifiche da applicare al ciclo di vita, nell'ordine in cui arrivano."""
        return [e.notification for e in self.events(provider_id, now=now)
                if e.notification is not None]

    def receipts(self, provider_id: str, *, now: datetime | None = None,
                 content: bytes | None = None) -> list[MockArtifact]:
        """Le ricevute emesse finora."""
        return [e.artifact for e in self.events(provider_id, now=now, content=content)
                if e.artifact is not None]

    def status(self, provider_id: str, *, now: datetime | None = None) -> TransportStatus:
        """Lo stato attuale, nella forma di ogni altro trasporto."""
        try:
            submission = self.submission(provider_id)
        except ProviderConfigError as exc:
            return TransportStatus(transport="mock", provider_id=provider_id,
                                   status=STATUS_UNKNOWN, message=str(exc), raw={"mock": True})
        events = submission.events(now or self.now())
        if not events:
            return TransportStatus(transport="mock", provider_id=provider_id,
                                   status=STATUS_UNKNOWN, sdi_id=submission.network_id,
                                   message="Il documento non è ancora stato preso in carico.",
                                   raw=submission.to_dict(now or self.now()))
        last = events[-1]
        return TransportStatus(
            transport="mock", provider_id=provider_id, status=last.status,
            sdi_id=submission.network_id, sdi_status=last.key, message=last.message,
            raw=submission.to_dict(now or self.now()))

    def result(self, submission: MockSubmission) -> SubmissionResult:
        """L'esito dell'invio, nella forma di ogni altro trasporto."""
        events = submission.events(self.now())
        last = events[-1] if events else None
        return SubmissionResult(
            transport="mock", status=last.status if last else STATUS_UNKNOWN,
            provider_id=submission.provider_id, sdi_id=submission.network_id,
            filename=submission.filename, message=last.message if last else None,
            raw=submission.to_dict(self.now()))

    def run(self, provider_id: str) -> list[MockEvent]:
        """Il percorso fino in fondo, quale che sia l'ora.

        Con un orologio simulato lo porta anche all'ultimo passo, così ciò che
        si legge dopo è coerente con ciò che si è appena visto.
        """
        submission = self.submission(provider_id)
        events = submission.events(None)
        if events and getattr(self.clock, "set", None) is not None and events[-1].at > self.now():
            self.clock.set(events[-1].at)  # type: ignore[attr-defined]
        return events

    # ── il percorso intero ────────────────────────────────────────────
    def simulate(self, invoice: Invoice, *, scenario: str | None = None, b2g: bool = False,
                 standard: str | None = None, country: str | None = None,
                 **renderer_options: Any) -> MockRun:
        """Emette ``invoice`` e ne segue il percorso fino all'ultimo esito.

        È il giro completo in una chiamata: validazione, resa nel formato del
        paese, regole della rete, percorso, notifiche applicate al ciclo di
        vita. Una fattura che il pacchetto stesso rifiuta di rendere non arriva
        alla rete: il motivo è nel rilievo ``MOCK-NOT-RENDERED``, e lo stato è
        ``failed``.
        """
        from ..countries import renderer_for_country

        lifecycle = Lifecycle()
        seller_country = country or invoice.seller.country_code
        try:
            invoice.validate()
            renderer = renderer_for_country(seller_country, b2g=b2g, standard=standard,
                                            **renderer_options)
            self._transmit_today(renderer)
            rendered = renderer.render(invoice)
        except EInvoiceError as exc:
            lifecycle.transition(InvoiceState.FAILED, str(exc))
            finding = Finding(code="MOCK-NOT-RENDERED", rule_set="mock", message=str(exc),
                              hint="Il documento non supera la validazione del pacchetto: "
                                   "non sarebbe mai arrivato alla rete.")
            return MockRun(None, [], lifecycle, None, [finding])
        lifecycle.transition(InvoiceState.VALIDATED, f"validato ({rendered.standard})")
        lifecycle.transition(InvoiceState.QUEUED, "in coda (mock)")
        try:
            submission = self.submit(rendered, invoice, country=seller_country, b2g=b2g,
                                     scenario=scenario)
        except ProviderError as exc:
            lifecycle.transition(InvoiceState.FAILED, str(exc))
            return MockRun(None, [], lifecycle, rendered, [])
        events = self.run(submission.provider_id)
        if events and events[0].status == STATUS_ERROR:
            lifecycle.transition(InvoiceState.FAILED, events[0].message)
            return MockRun(submission, events, lifecycle, rendered, submission.findings)
        lifecycle.transition(InvoiceState.SENT, events[0].message if events else "inviato",
                             at=submission.submitted_at)
        for event in events:
            if event.notification is not None:
                lifecycle.apply(event.notification, actor=submission.workflow.key)
        return MockRun(submission, events, lifecycle, rendered, submission.findings)

    def scenarios_for(self, invoice: Invoice, *, b2g: bool = False,
                      standard: str | None = None) -> dict[str, MockRun]:
        """Ogni scenario che la rete di questo documento prevede, eseguito.

        Ognuno in un ambiente pulito: altrimenti dal secondo in poi lo stesso
        documento sarebbe, giustamente, un duplicato.
        """
        from ..countries import renderer_for_country

        standard = standard or renderer_for_country(
            invoice.seller.country_code, b2g=b2g).standard
        workflow = workflow_for(
            invoice.seller.country_code,
            b2g=b2g or invoice.transmission_format.value == "FPA12", standard=standard)
        out: dict[str, MockRun] = {}
        for name in workflow.scenarios:
            env = MockEnvironment(clock=MockClock(self.now()), step=None,
                                  enforce_rules=self.enforce_rules,
                                  strict_formats=self.strict_formats)
            out[name] = env.simulate(invoice, scenario=name, b2g=b2g, standard=standard)
        return out

    # ── il ciclo passivo ──────────────────────────────────────────────
    def inbound(self, invoice: Invoice, *, standard: str | None = None) -> list[MockArtifact]:
        """Una fattura **ricevuta**, come arriva a chi la deve registrare.

        Per SdI sono due file: la fattura e la notifica dei metadati che la
        accompagna (``MT``), col nome e l'identificativo che SdI le ha dato.
        Per le altre reti è il solo documento.
        """
        from ..countries import renderer_for_country

        renderer = renderer_for_country(invoice.seller.country_code, standard=standard)
        self._transmit_today(renderer)
        rendered = renderer.render(invoice)
        files = [MockArtifact(name=rendered.filename, kind="invoice", mime=rendered.mime,
                              content=rendered.content)]
        if rendered.standard == "fatturapa":
            sdi = check_sdi_file(rendered.content, received_on=self.now().date(), record=False)
            files.append(build_receipt(
                "MT", flow="pa" if sdi.public_administration else "b2b",
                sdi_id=sdi_identifier(rendered.content, rendered.filename),
                invoice_filename=rendered.filename, content=rendered.content,
                received_at=self.now(), recipient_code=sdi.recipient_code or "0000000",
                transmission_format=sdi.format))
        return files


_DEFAULT: MockEnvironment | None = None


def default_environment() -> MockEnvironment:
    """L'ambiente condiviso dal trasporto ``mock`` quando non gliene si dà uno."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = MockEnvironment()
    return _DEFAULT
