"""VERI*FACTU: il servizio web dell'AEAT che riceve i registri di fatturazione.

SOAP 1.1, una risposta per ogni registro, il tempo da aspettare prima del
messaggio seguente. Forma dagli XSD dell'AEAT (``RespuestaSuministro.xsd``) e
dalla «Descripción del servicio web» v1.0.3, letta il 2026-12-26; i controlli
sono in :mod:`.verifactu_rules`.

**Esiti chiesti per nome.** ``duplicate`` risponde 3000 col registro già
presente. ``rejected:1104,2000`` dà un codice a ogni registro, nell'ordine; un
codice che respinge tutto il messaggio (3500–3503, 4102–4141) diventa un
``Fault``. Gli altri esiti della rete non hanno un corrispettivo: la risposta è
sincrona e un cliente non c'è.

**Il tempo d'attesa** (``TiempoEsperaEnvio``) è di 60 secondi, o quello scritto
in ``extra["wait_seconds"]``. Cosa faccia l'AEAT a chi non aspetta non è
pubblicato, quindi il messaggio passa lo stesso e si annota: nel documento
``notes["too_early"]`` dice se è arrivato prima del tempo.

**Il certificato** si presenta nel TLS. ``bad_credentials`` è il ``Fault`` 4112
(il titolare non può presentare per questo obbligato), ``expired_token`` un
collegamento che non si apre.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, ClassVar
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from ...mock.environment import MockSubmission
from ...mock.workflows import Step, Workflow
from ...transport.base import STATUS_ACCEPTED, STATUS_REJECTED
from ..model import NotSent, SimRequest, SimResponse, text_response
from ..network import SimulatedNetwork
from ..scenarios import Fault, Plan
from . import soap
from .base import Service, Settings, keep
from .elements import child, local_name, text
from .verifactu_rules import Record, Verdict, describe, judge, read_record

__all__ = ["VerifactuService"]

_BASE = ("https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/"
         "aeat/tike/cont/ws")
_WAIT_SECONDS = 60
_MAX_RECORDS = 1000
#: Quanti registri si ricordano, per riconoscere un duplicato.
_KEPT_RECORDS = 100_000
#: I codici tecnici: il ``Fault`` è del server, e il messaggio si rimanda uguale.
_TECHNICAL = frozenset({3500, 3501, 4103, 4108, 4110, 4111, 4128, 4134})
#: ``EstadoRegistro`` di una risposta → ``EstadoRegistroDuplicado`` della prossima.
_HELD = {"Correcto": "Correcta", "AceptadoConErrores": "AceptadaConErrores"}

#: Il mock non ha un percorso per i registri: l'AEAT risponde subito, e il
#: percorso è un passo solo.
_WORKFLOW = Workflow(
    key="verifactu", network="aeat", title="VERI*FACTU (AEAT)", model="reporting",
    formats=("verifactu",), default="accepted",
    steps={"OK": Step("OK", STATUS_ACCEPTED, "Correcto", "L'AEAT ha registrato il messaggio."),
           "KO": Step("KO", STATUS_REJECTED, "Incorrecto", "L'AEAT non ha registrato niente.",
                      positive=False)},
    scenarios={"accepted": ("OK",), "rejected": ("KO",)})


def _refuses_all(code: int) -> bool:
    return 3500 <= code <= 3503 or 4102 <= code <= 4141


def _tag(name: str, value: str, prefix: str = "R") -> str:
    return f"<{prefix}:{name}>{escape(value)}</{prefix}:{name}>"


def _copy(element: ElementTree.Element) -> str:
    """Il contenuto dell'intestazione ricevuta, da ripetere nella risposta."""
    inner = "".join(_copy(found) for found in element)
    return f"<I:{local_name(element)}>{inner or escape((element.text or '').strip())}" \
           f"</I:{local_name(element)}>"


class VerifactuService(Service):
    shape = "verifactu"
    operations: ClassVar[tuple[str, ...]] = ("any", "send")

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self.wait_seconds = int(settings.extra.get("wait_seconds") or _WAIT_SECONDS)
        #: Chiave del registro → (richiesta che l'ha portato, stato).
        self._held: dict[str, tuple[str, str]] = {}
        self._systems: dict[str, bool] = {}
        self._last: dict[str, datetime] = {}

    def route(self, request: SimRequest) -> str | None:
        return "send" if request.path.endswith("/VerifactuSOAP") else None

    def authorized(self, request: SimRequest) -> bool:
        return True

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        return text_response(f"<html><body><h1>{status}</h1>{escape(message)}</body></html>", status)

    def _fault(self, code: int, detail: str = "") -> SimResponse:
        kind = "Server" if code in _TECHNICAL else "Client"
        return soap.fault(kind, f"Codigo[{code}].{describe(code)}{f' {detail}' if detail else ''}")

    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        if fault.name in ("bad_credentials", "forbidden"):
            return self._fault(4112)
        if fault.name == "expired_token":
            raise NotSent("Certificato scaduto: rifiutato durante il TLS (simulato)")
        return super().refuse(fault, operation)

    # ── un messaggio ──────────────────────────────────────────────────
    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if request.method == "GET":
            return self._fault(4135)
        message = soap.read_payload(request.body, request.header("Content-Type"))
        header = child(message, "Cabecera")
        if message is None or header is None or local_name(message) != "RegFactuSistemaFacturacion":
            return self._fault(4103 if message is None else 4102)
        taxpayer = text(header, "ObligadoEmision", "NIF")
        found = [read_record(holder) for holder in message if local_name(holder) == "RegistroFactura"]
        records = [record for record in found if record is not None]
        if not taxpayer or not records or len(records) != len(found):
            return self._fault(4102)
        if len(records) > _MAX_RECORDS:
            return self._fault(4113)
        asked = self._asked(plan)
        refused = next((code for code in asked if _refuses_all(code)), None)
        if refused is not None:
            return self._fault(refused)
        return self._register(request, header, taxpayer, records, asked, plan)

    @staticmethod
    def _asked(plan: Plan) -> list[int]:
        """I codici scritti nello scenario, uno per registro."""
        name, _, codes = plan.outcome.partition(":")
        if name == "duplicate":
            return [3000]
        if name != "rejected":
            return []
        return [int(code) for code in codes.replace(".", ",").split(",") if code.isdigit()] or [1100]

    def _register(self, request: SimRequest, header: ElementTree.Element, taxpayer: str,
                  records: list[Record], asked: list[int], plan: Plan) -> SimResponse:
        now, ticket = self.network.now(), self.network.ids.text()[:20]
        lines, verdicts = [], []
        for index, record in enumerate(records):
            code = asked[index] if index < len(asked) else self._judge(record, taxpayer, now)
            verdict = Verdict.of(code)
            lines.append(self._line(record, verdict, ticket))
            verdicts.append(verdict)
            if verdict.accepted:
                self._hold(record, verdict, ticket)
        accepted = any(verdict.accepted for verdict in verdicts)
        whole = "Incorrecto" if not accepted else "Correcto" if all(
            verdict.status == "Correcto" for verdict in verdicts) else "ParcialmenteCorrecto"
        csv = self.network.ids.csv() if accepted else ""
        self._note(request, taxpayer, csv or ticket, accepted, plan, now, records=[
            {"number": record.number, "status": verdict.status, "error_code": verdict.code}
            for record, verdict in zip(records, verdicts, strict=True)])
        presented = (f"{_tag('CSV', csv)}<R:DatosPresentacion>{_tag('NIFPresentador', taxpayer, 'I')}"
                     f"{_tag('TimestampPresentacion', now.isoformat(timespec='seconds'), 'I')}"
                     "</R:DatosPresentacion>") if csv else ""
        return soap.answer(
            f'<R:RespuestaRegFactuSistemaFacturacion xmlns:R="{_BASE}/RespuestaSuministro.xsd" '
            f'xmlns:I="{_BASE}/SuministroInformacion.xsd">{presented}'
            f"<R:Cabecera>{''.join(_copy(found) for found in header)}</R:Cabecera>"
            f"{_tag('TiempoEsperaEnvio', str(self.wait_seconds))}{_tag('EstadoEnvio', whole)}"
            f"{''.join(lines)}</R:RespuestaRegFactuSistemaFacturacion>")

    def _judge(self, record: Record, taxpayer: str, now: datetime) -> int | None:
        return judge(record, taxpayer, exists="|".join(record.key) in self._held,
                     system_known="|".join(record.system) in self._systems, now=now)

    def _hold(self, record: Record, verdict: Verdict, ticket: str) -> None:
        status = "Anulada" if record.cancels else _HELD[verdict.status]
        keep(self._held, "|".join(record.key), (ticket, status), _KEPT_RECORDS)
        keep(self._systems, "|".join(record.system), True)

    def _note(self, request: SimRequest, taxpayer: str, key: str, accepted: bool, plan: Plan,
              now: datetime, **notes: Any) -> None:
        """Ricorda il messaggio, e se è arrivato prima del tempo chiesto."""
        last = self._last.get(taxpayer)
        early = last is not None and now - last < timedelta(seconds=self.wait_seconds)
        keep(self._last, taxpayer, now)
        self.network.remember(key, MockSubmission(
            provider_id=key, workflow=_WORKFLOW, scenario="accepted" if accepted else "rejected",
            requested=plan.outcome, submitted_at=now, step=timedelta(0), network_id=key,
            filename="registros.xml", standard="verifactu", country="ES", content=request.body),
            plan, too_early=early and len(notes["records"]) < _MAX_RECORDS, **notes)

    # ── la risposta su un registro ────────────────────────────────────
    def _line(self, record: Record, verdict: Verdict, ticket: str) -> str:
        operation = _tag("TipoOperacion", "Anulacion" if record.cancels else "Alta", "I") + "".join(
            _tag(name, record.value(name), "I") for name in (
                "Subsanacion", "RechazoPrevio", "SinRegistroPrevio") if record.value(name))
        reference = _tag("RefExterna", record.value("RefExterna")) if record.value("RefExterna") else ""
        failure = "" if verdict.code is None else (
            _tag("CodigoErrorRegistro", str(verdict.code))
            + _tag("DescripcionErrorRegistro", describe(verdict.code)))
        if verdict.code == 3000:
            request, status = self._held.get("|".join(record.key), (ticket, "Correcta"))
            failure += (f"<R:RegistroDuplicado>{_tag('IdPeticionRegistroDuplicado', request, 'I')}"
                        f"{_tag('EstadoRegistroDuplicado', status, 'I')}</R:RegistroDuplicado>")
        return (f"<R:RespuestaLinea><R:IDFactura>{_tag('IDEmisorFactura', record.issuer, 'I')}"
                f"{_tag('NumSerieFactura', record.number, 'I')}"
                f"{_tag('FechaExpedicionFactura', record.day, 'I')}</R:IDFactura>"
                f"<R:Operacion>{operation}</R:Operacion>{reference}"
                f"{_tag('EstadoRegistro', verdict.status)}{failure}</R:RespuestaLinea>")
