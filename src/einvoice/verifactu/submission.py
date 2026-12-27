"""The VERI*FACTU submission: XML, SOAP envelope, the AEAT answer, flow control.

One message (``RegFactuSistemaFacturacion``) carries up to 1,000 records —
registrations and cancellations mixed — for one taxpayer. The AEAT answers
synchronously, per record (Correcto / AceptadoConErrores / Incorrecto) and for
the whole message (Correcto / ParcialmenteCorrecto / Incorrecto), and states
how long to wait before the next message (``TiempoEsperaEnvio``).

Sources (AEAT developers' portal, read on 2026-12-08): «Sistemas Informáticos
de Facturación: remisión voluntaria y bajo requerimiento» v1.0.3 (28/07/2025)
— SOAP 1.1 document/literal, UTF-8, qualified certificate, the response, the
flow control of art. 16.2 of the Order (60 seconds initially) —, the WSDL
``SistemaFacturacion.wsdl`` (the endpoints) and ``errores.properties`` (the
three families of error codes).
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from xml.etree import ElementTree as ET

from .._xml import parse_untrusted as parse_untrusted
from .._xml import read_root, reader, serialize
from ..errors import ProviderError, ValidationError
from ..formats.base import xml_text
from .records import (
    CancellationRecord,
    Counterparty,
    ForeignId,
    InvoiceId,
    InvoiceRecord,
    SoftwareInfo,
    TaxLine,
    _check_nif,
    _check_text,
    _date_text,
    _rate_text,
    _timestamp,
    amount_text,
)

__all__ = [
    "NS_LR", "NS_SI", "NS_RESPONSE", "SOAP_NS", "ENDPOINTS", "MAX_RECORDS",
    "DEFAULT_WAIT_SECONDS", "build_submission", "soap_envelope",
    "RecordOutcome", "SubmissionResponse", "VerifactuFault", "parse_response",
    "FlowControl", "error_category", "ERRORS_REJECTING_SUBMISSION",
    "ERRORS_REJECTING_RECORD", "ERRORS_ACCEPTED", "ERRORS_NOT_TO_AMEND",
]

_BASE = "https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws"
NS_LR = f"{_BASE}/SuministroLR.xsd"
NS_SI = f"{_BASE}/SuministroInformacion.xsd"
NS_RESPONSE = f"{_BASE}/RespuestaSuministro.xsd"
SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
_PREFIXES = {"sum": NS_LR, "sum1": NS_SI, "soapenv": SOAP_NS}

#: The VERI*FACTU ports of ``SistemaFacturacion.wsdl`` (tikeV1.0). The «sello»
#: hosts are for a seal certificate (certificado de sello electrónico) instead
#: of a personal or representative one.
ENDPOINTS = {
    "production": "https://www1.agenciatributaria.gob.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
    "production_seal": "https://www10.agenciatributaria.gob.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
    "test": "https://prewww1.aeat.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
    "test_seal": "https://prewww10.aeat.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
}
#: «El número máximo de registros por envío es de 1.000.»
MAX_RECORDS = 1000
#: Art. 16.2 of the Order: the waiting time «tomará inicialmente el valor de 60 segundos».
DEFAULT_WAIT_SECONDS = 60

#: ``errores.properties`` (tikeV1.0), three families. Codes that reject the
#: whole message (answered as a SOAP Fault):
ERRORS_REJECTING_SUBMISSION = frozenset(range(3500, 3504)) | frozenset(range(4102, 4142))
#: …codes that reject one record (or the message, when the error is in the header):
ERRORS_REJECTING_RECORD = (
    frozenset(range(1100, 1113)) | frozenset(range(1114, 1141)) | frozenset(range(1142, 1204))
    | frozenset(range(1205, 1278)) | frozenset(range(1281, 1294)) | frozenset(range(3000, 3005))
)
#: …and codes with which the record is accepted but must be amended.
ERRORS_ACCEPTED = frozenset(range(2000, 2010))
#: Accepted-with-errors codes the validations document (v1.2.2, 4.3.1)
#: exempts from amendment: a ClaveRegimen missing under IPSI (2009) and a
#: generation timestamp ahead of the AEAT clock (2004).
ERRORS_NOT_TO_AMEND = frozenset({2004, 2009})


def error_category(code: int | None) -> str | None:
    """``"submission"`` | ``"record"`` | ``"accepted"`` | ``None`` (unknown code)."""
    if code is None:
        return None
    if code in ERRORS_REJECTING_SUBMISSION:
        return "submission"
    if code in ERRORS_REJECTING_RECORD:
        return "record"
    if code in ERRORS_ACCEPTED:
        return "accepted"
    return None


# ── writing ────────────────────────────────────────────────────────────────


def _sf(parent: ET.Element, tag: str, text: str | None = None) -> ET.Element:
    el = ET.SubElement(parent, f"sum1:{tag}")
    if text is not None:
        el.text = xml_text(text)
    return el


def _yes(flag: bool) -> str:
    return "S" if flag else "N"


def _person(parent: ET.Element, tag: str, who: Counterparty) -> None:
    node = _sf(parent, tag)
    _sf(node, "NombreRazon", _check_text(who.name, 120, f"{tag}: NombreRazon"))
    if who.nif is not None:
        _sf(node, "NIF", _check_nif(who.nif, f"{tag}: NIF"))
    else:
        assert who.foreign is not None
        _foreign(node, who.foreign, tag)


def _foreign(parent: ET.Element, fid: ForeignId, where: str) -> None:
    node = _sf(parent, "IDOtro")
    if fid.country:
        _sf(node, "CodigoPais", fid.country.upper())
    _sf(node, "IDType", fid.id_type)
    _sf(node, "ID", _check_text(fid.id, 20, f"{where}: ID"))


def _invoice_id(parent: ET.Element, tag: str, iid: InvoiceId, *, cancelled: bool = False) -> None:
    node = _sf(parent, tag)
    suffix = "Anulada" if cancelled else ""
    _sf(node, f"IDEmisorFactura{suffix}", iid.issuer_nif)
    _sf(node, f"NumSerieFactura{suffix}", iid.number)
    _sf(node, f"FechaExpedicionFactura{suffix}", _date_text(iid.issue_date))


def _chain(parent: ET.Element, record: InvoiceRecord | CancellationRecord) -> None:
    node = _sf(parent, "Encadenamiento")
    if record.previous is None:
        _sf(node, "PrimerRegistro", "S")
        return
    prev = _sf(node, "RegistroAnterior")
    _sf(prev, "IDEmisorFactura", record.previous.invoice.issuer_nif)
    _sf(prev, "NumSerieFactura", record.previous.invoice.number)
    _sf(prev, "FechaExpedicionFactura", _date_text(record.previous.invoice.issue_date))
    _sf(prev, "Huella", record.previous.fingerprint)


def _software(parent: ET.Element, sw: SoftwareInfo) -> None:
    node = _sf(parent, "SistemaInformatico")
    _sf(node, "NombreRazon", sw.producer_name)
    if sw.producer_nif is not None:
        _sf(node, "NIF", sw.producer_nif)
    else:
        assert sw.producer_foreign is not None
        _foreign(node, sw.producer_foreign, "SistemaInformatico")
    _sf(node, "NombreSistemaInformatico", sw.name)
    _sf(node, "IdSistemaInformatico", sw.system_id)
    _sf(node, "Version", sw.version)
    _sf(node, "NumeroInstalacion", sw.installation_number)
    _sf(node, "TipoUsoPosibleSoloVerifactu", _yes(sw.verifactu_only))
    _sf(node, "TipoUsoPosibleMultiOT", _yes(sw.multi_taxpayer))
    _sf(node, "IndicadorMultiplesOT", _yes(sw.multiple_taxpayers))


def _detail(parent: ET.Element, line: TaxLine) -> None:
    node = _sf(parent, "DetalleDesglose")
    _sf(node, "Impuesto", line.tax)
    if line.regime is not None:
        _sf(node, "ClaveRegimen", line.regime)
    if line.exemption is not None:
        _sf(node, "OperacionExenta", line.exemption)
    else:
        assert line.operation is not None
        _sf(node, "CalificacionOperacion", line.operation)
    if line.rate is not None:
        _sf(node, "TipoImpositivo", _rate_text(line.rate))
    _sf(node, "BaseImponibleOimporteNoSujeto", amount_text(line.base))
    if line.base_at_cost is not None:
        _sf(node, "BaseImponibleACoste", amount_text(line.base_at_cost))
    if line.amount is not None:
        _sf(node, "CuotaRepercutida", amount_text(line.amount))
    if line.surcharge_rate is not None:
        _sf(node, "TipoRecargoEquivalencia", _rate_text(line.surcharge_rate))
    if line.surcharge_amount is not None:
        _sf(node, "CuotaRecargoEquivalencia", amount_text(line.surcharge_amount))


def _registration(parent: ET.Element, r: InvoiceRecord) -> None:
    node = _sf(parent, "RegistroAlta")
    _sf(node, "IDVersion", "1.0")
    _invoice_id(node, "IDFactura", r.invoice)
    if r.external_ref:
        _sf(node, "RefExterna", r.external_ref)
    _sf(node, "NombreRazonEmisor", r.issuer_name)
    if r.amendment:
        _sf(node, "Subsanacion", "S")
    if r.previous_rejection is not None:
        _sf(node, "RechazoPrevio", r.previous_rejection)
    _sf(node, "TipoFactura", r.invoice_type)
    if r.correction_type is not None:
        _sf(node, "TipoRectificativa", r.correction_type)
    if r.corrected:
        block = _sf(node, "FacturasRectificadas")
        for iid in r.corrected:
            _invoice_id(block, "IDFacturaRectificada", iid)
    if r.replaced:
        block = _sf(node, "FacturasSustituidas")
        for iid in r.replaced:
            _invoice_id(block, "IDFacturaSustituida", iid)
    if r.corrected_base is not None and r.corrected_tax is not None:
        block = _sf(node, "ImporteRectificacion")
        _sf(block, "BaseRectificada", amount_text(r.corrected_base))
        _sf(block, "CuotaRectificada", amount_text(r.corrected_tax))
        if r.corrected_surcharge is not None:
            _sf(block, "CuotaRecargoRectificado", amount_text(r.corrected_surcharge))
    if r.operation_date is not None and r.operation_date != r.invoice.issue_date:
        _sf(node, "FechaOperacion", _date_text(r.operation_date))
    _sf(node, "DescripcionOperacion", r.description)
    if r.simplified_art_7273:
        _sf(node, "FacturaSimplificadaArt7273", "S")
    if r.no_recipient_art_61d:
        _sf(node, "FacturaSinIdentifDestinatarioArt61d", "S")
    if r.macrodata:
        _sf(node, "Macrodato", "S")
    if r.issued_by is not None:
        _sf(node, "EmitidaPorTerceroODestinatario", r.issued_by)
    if r.third_party is not None:
        _person(node, "Tercero", r.third_party)
    if r.recipients:
        block = _sf(node, "Destinatarios")
        for who in r.recipients:
            _person(block, "IDDestinatario", who)
    if r.coupon:
        _sf(node, "Cupon", "S")
    breakdown = _sf(node, "Desglose")
    for line in r.breakdown:
        _detail(breakdown, line)
    _sf(node, "CuotaTotal", amount_text(r.total_tax))
    _sf(node, "ImporteTotal", amount_text(r.total_amount))
    _chain(node, r)
    _software(node, r.software)
    _sf(node, "FechaHoraHusoGenRegistro", _timestamp(r.generated_at))
    if r.agreement_number:
        _sf(node, "NumRegistroAcuerdoFacturacion", r.agreement_number)
    if r.system_agreement_id:
        _sf(node, "IdAcuerdoSistemaInformatico", r.system_agreement_id)
    _sf(node, "TipoHuella", "01")
    _sf(node, "Huella", r.fingerprint)


def _cancellation(parent: ET.Element, r: CancellationRecord) -> None:
    node = _sf(parent, "RegistroAnulacion")
    _sf(node, "IDVersion", "1.0")
    _invoice_id(node, "IDFactura", r.invoice, cancelled=True)
    if r.external_ref:
        _sf(node, "RefExterna", r.external_ref)
    if r.no_previous_record:
        _sf(node, "SinRegistroPrevio", "S")
    if r.previous_rejection:
        _sf(node, "RechazoPrevio", "S")
    if r.generated_by is not None:
        _sf(node, "GeneradoPor", r.generated_by)
    if r.generator is not None:
        _person(node, "Generador", r.generator)
    _chain(node, r)
    _software(node, r.software)
    _sf(node, "FechaHoraHusoGenRegistro", _timestamp(r.generated_at))
    _sf(node, "TipoHuella", "01")
    _sf(node, "Huella", r.fingerprint)


def build_submission(
    records: Iterable[InvoiceRecord | CancellationRecord],
    *,
    taxpayer_name: str,
    taxpayer_nif: str,
    representative: Counterparty | None = None,
    incident: bool = False,
    verifactu_end: date | None = None,
) -> bytes:
    """The ``RegFactuSistemaFacturacion`` message (the SOAP body content).

    ``taxpayer_*`` is ``Cabecera/ObligadoEmision``: every record's issuer must
    be that NIF (the AEAT rejects the record otherwise). ``incident`` marks a
    submission delayed by a technical problem (``Incidencia``);
    ``verifactu_end`` announces the last day the system will act as
    VERI*FACTU (``FechaFinVeriFactu``).

    :raises ValidationError: no records, more than 1,000, or a record of
        another issuer.
    """
    items = list(records)
    if not items:
        raise ValidationError("VERI*FACTU: un invio vuole almeno un registro")
    if len(items) > MAX_RECORDS:
        raise ValidationError(
            f"VERI*FACTU: {len(items)} registri in un invio (al massimo {MAX_RECORDS})")
    nif = _check_nif(taxpayer_nif, "ObligadoEmision")
    for r in items:
        if r.invoice.issuer_nif != nif:
            raise ValidationError(
                f"VERI*FACTU: il registro {r.invoice.number} è di un NIF diverso: "
                "l'invio di ogni NIF va a parte (validazioni 3.1.3.1)")
    root = ET.Element("sum:RegFactuSistemaFacturacion")
    header = ET.SubElement(root, "sum:Cabecera")
    obligado = _sf(header, "ObligadoEmision")
    _sf(obligado, "NombreRazon", _check_text(taxpayer_name, 120, "ObligadoEmision: NombreRazon"))
    _sf(obligado, "NIF", nif)
    if representative is not None:
        if representative.nif is None:
            raise ValidationError("VERI*FACTU: il Representante si identifica col NIF")
        rep = _sf(header, "Representante")
        _sf(rep, "NombreRazon", _check_text(representative.name, 120, "Representante"))
        _sf(rep, "NIF", _check_nif(representative.nif, "Representante"))
    if incident or verifactu_end is not None:
        voluntary = _sf(header, "RemisionVoluntaria")
        if verifactu_end is not None:
            _sf(voluntary, "FechaFinVeriFactu", _date_text(verifactu_end))
        if incident:
            _sf(voluntary, "Incidencia", "S")
    for r in items:
        holder = ET.SubElement(root, "sum:RegistroFactura")
        if isinstance(r, InvoiceRecord):
            _registration(holder, r)
        else:
            _cancellation(holder, r)
    return serialize(root, _PREFIXES, indent=False)


def soap_envelope(body: bytes) -> bytes:
    """Wrap a ``RegFactuSistemaFacturacion`` message in a SOAP 1.1 envelope."""
    inner = ET.fromstring(body)
    prefix_of = {uri: prefix for prefix, uri in _PREFIXES.items()}
    for el in inner.iter():
        uri, _, name = el.tag[1:].partition("}")
        if uri in prefix_of:
            el.tag = f"{prefix_of[uri]}:{name}"
    envelope = ET.Element("soapenv:Envelope")
    ET.SubElement(envelope, "soapenv:Header")
    ET.SubElement(envelope, "soapenv:Body").append(inner)
    return serialize(envelope, _PREFIXES, indent=False)


# ── reading the answer ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class RecordOutcome:
    """``RespuestaLinea``: the AEAT's verdict on one record."""

    invoice: InvoiceId | None
    operation: str
    status: str
    error_code: int | None = None
    error_description: str | None = None
    external_ref: str | None = None
    duplicate_request_id: str | None = None
    duplicate_status: str | None = None

    @property
    def accepted(self) -> bool:
        """Registered at the AEAT (with or without admissible errors)."""
        return self.status in ("Correcto", "AceptadoConErrores")

    @property
    def needs_amendment(self) -> bool:
        """Accepted with errors that must still be corrected with a
        «subsanación» record (validations 4.3.1)."""
        return (self.status == "AceptadoConErrores"
                and self.error_code not in ERRORS_NOT_TO_AMEND)


@dataclass(frozen=True)
class SubmissionResponse:
    """The whole answer to one message."""

    status: str
    wait_seconds: int
    records: tuple[RecordOutcome, ...] = ()
    csv: str | None = None
    presenter_nif: str | None = None
    submitted_at: datetime | None = None

    @property
    def rejected(self) -> tuple[RecordOutcome, ...]:
        return tuple(r for r in self.records if r.status == "Incorrecto")

    def outcome_for(self, number: str) -> RecordOutcome | None:
        return next((r for r in self.records if r.invoice and r.invoice.number == number), None)


class VerifactuFault(ProviderError):
    """The AEAT refused the whole message (SOAP Fault).

    ``code`` is the number inside ``Codigo[…]`` when the fault string has one;
    ``retryable`` is True for a ``Server`` fault, which the specification says
    to simply send again, and False for a ``Client`` fault, which has to be
    corrected first.
    """

    def __init__(self, message: str, *, code: int | None, retryable: bool, raw: dict | None = None):
        super().__init__(message, status="error", raw=raw or {})
        self.code = code
        self.retryable = retryable


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(el: ET.Element | None, name: str) -> ET.Element | None:
    if el is None:
        return None
    for child in el.iter():
        if _local(child.tag) == name:
            return child
    return None


def _child_text(el: ET.Element | None, name: str) -> str | None:
    if el is None:
        return None
    for child in el:
        if _local(child.tag) == name:
            return (child.text or "").strip() or None
    return None


def _parse_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return datetime.strptime(text, "%d-%m-%Y").date()
    except ValueError:
        return None


@reader
def parse_response(xml: bytes | str) -> SubmissionResponse:
    """Read the AEAT answer (the SOAP envelope or the bare
    ``RespuestaRegFactuSistemaFacturacion``).

    :raises VerifactuFault: the answer is a SOAP Fault.
    :raises ValidationError: the answer is not one of the two.
    """
    root = read_root(xml)
    fault = _find(root, "Fault")
    if fault is not None:
        faultcode = (_child_text(fault, "faultcode") or "").strip()
        faultstring = (_child_text(fault, "faultstring") or "").strip()
        code = None
        if "Codigo[" in faultstring:
            digits = faultstring.split("Codigo[", 1)[1].split("]", 1)[0]
            code = int(digits) if digits.isdigit() else None
        raise VerifactuFault(
            f"AEAT ha rifiutato l'invio ({faultcode}): {faultstring}",
            code=code, retryable=faultcode.endswith("Server"),
            raw={"faultcode": faultcode, "faultstring": faultstring})
    answer = _find(root, "RespuestaRegFactuSistemaFacturacion")
    if answer is None:
        raise ValidationError("Risposta AEAT senza RespuestaRegFactuSistemaFacturacion")
    wait = _child_text(answer, "TiempoEsperaEnvio")
    presentation = _find(answer, "DatosPresentacion")
    stamp = _child_text(presentation, "TimestampPresentacion")
    submitted = None
    if stamp:
        try:
            submitted = datetime.fromisoformat(stamp)
        except ValueError:
            submitted = None
    outcomes = []
    for line in answer:
        if _local(line.tag) != "RespuestaLinea":
            continue
        idf = _find(line, "IDFactura")
        iid = None
        if idf is not None:
            day = _parse_date(_child_text(idf, "FechaExpedicionFactura"))
            nif = _child_text(idf, "IDEmisorFactura")
            number = _child_text(idf, "NumSerieFactura")
            if day and nif and number:
                try:
                    iid = InvoiceId(nif, number, day)
                except ValidationError:
                    iid = None
        operation = _find(line, "Operacion")
        duplicate = _find(line, "RegistroDuplicado")
        code_text = _child_text(line, "CodigoErrorRegistro")
        outcomes.append(RecordOutcome(
            invoice=iid,
            operation=_child_text(operation, "TipoOperacion") or "",
            status=_child_text(line, "EstadoRegistro") or "",
            error_code=int(code_text) if code_text and code_text.isdigit() else None,
            error_description=_child_text(line, "DescripcionErrorRegistro"),
            external_ref=_child_text(line, "RefExterna"),
            duplicate_request_id=_child_text(duplicate, "IdPeticionRegistroDuplicado"),
            duplicate_status=_child_text(duplicate, "EstadoRegistroDuplicado"),
        ))
    return SubmissionResponse(
        status=_child_text(answer, "EstadoEnvio") or "",
        wait_seconds=int(wait) if wait and wait.isdigit() else DEFAULT_WAIT_SECONDS,
        records=tuple(outcomes),
        csv=_child_text(answer, "CSV"),
        presenter_nif=_child_text(presentation, "NIFPresentador"),
        submitted_at=submitted,
    )


# ── flow control ───────────────────────────────────────────────────────────


@dataclass
class FlowControl:
    """Art. 16.2 of Orden HAC/1177/2024: after a message, the next one may go
    when ``wait_seconds`` have passed **or** when 1,000 records are waiting,
    whichever comes first. The AEAT updates ``wait_seconds`` in every answer.

    Persist :attr:`last_sent` and :attr:`wait_seconds` with the queue: a
    restarted worker that forgets them sends at once.
    """

    wait_seconds: int = DEFAULT_WAIT_SECONDS
    last_sent: datetime | None = None
    max_records: int = MAX_RECORDS
    history: list[int] = field(default_factory=list)

    def next_send_at(self) -> datetime | None:
        """When the waiting time runs out (``None``: nothing sent yet)."""
        if self.last_sent is None:
            return None
        return self.last_sent + timedelta(seconds=self.wait_seconds)

    def can_send(self, pending: int, now: datetime) -> bool:
        if pending <= 0:
            return False
        if pending >= self.max_records or self.last_sent is None:
            return True
        deadline = self.next_send_at()
        return deadline is not None and now >= deadline

    def batch_size(self, pending: int) -> int:
        """How many records the next message takes."""
        return min(pending, self.max_records)

    def sent(self, at: datetime, response: SubmissionResponse | None = None) -> None:
        """Record a message sent at ``at``, and the waiting time the answer set."""
        self.last_sent = at
        if response is not None:
            self.wait_seconds = response.wait_seconds
            self.history.append(response.wait_seconds)


def total_of(records: Iterable[InvoiceRecord]) -> Decimal:
    """Sum of ``ImporteTotal`` (signed) — a reconciliation aid."""
    return sum((r.total_amount for r in records), Decimal("0"))
