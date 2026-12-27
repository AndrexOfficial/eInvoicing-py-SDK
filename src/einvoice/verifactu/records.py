"""VERI*FACTU billing records: registration, cancellation, the hash chain.

Every invoice a Spanish billing system issues produces a *registro de
facturación* (Real Decreto 1007/2023, Orden HAC/1177/2024): a «registro de alta»
when the invoice is issued, a «registro de anulación» when it is cancelled.
Each record carries a SHA-256 fingerprint («huella») computed over some of its
own fields **and the fingerprint of the previous record of the same system**,
so the records form a chain nobody can edit without breaking it. A system in
VERI*FACTU mode also sends each record to the AEAT as soon as it is generated.

Sources (read on 2026-12-08, AEAT developers' portal):

* «Detalle de las especificaciones técnicas para generación de la huella o
  hash de los registros de facturación» v0.1.2 (27/08/2024) — the fields, their
  order, ``nombre=valor`` joined by ``&``, UTF-8, SHA-256, 64 upper-case hex
  digits; an absent field is written as ``nombre=``. Its three worked examples
  are the package's tests.
* «Diseños de registro» (``DsRegistroVeriFactu.xlsx`` v1.0) and the schemas
  ``SuministroLR.xsd`` / ``SuministroInformacion.xsd`` (tikeV1.0) — the
  structure, lengths and code lists L1–L17.
* «Documento de validaciones y errores» v1.2.2 (08/04/2026) — which
  combinations the AEAT rejects. The ones this module can check before sending
  are raised as :class:`~einvoice.errors.ValidationError` here.

The package does the arithmetic and the XML; **the host keeps the chain**. The
fingerprint of the last record (:class:`PreviousRecord`) must be stored
durably and the next record built from it, one at a time per installation:
two records built in parallel from the same predecessor fork the chain, and
the AEAT marks the second «aceptado con errores» (code 2000 or 2008).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..errors import ValidationError
from ..formats.base import xml_text
from ..money import D, q2

__all__ = [
    "InvoiceId", "ForeignId", "Counterparty", "SoftwareInfo", "TaxLine",
    "PreviousRecord", "InvoiceRecord", "CancellationRecord", "Chain",
    "invoice_record", "cancellation_record", "fingerprint_input", "fingerprint",
    "INVOICE_TYPES", "CORRECTION_TYPES", "TAXES", "REGIMES_IVA", "OPERATION_QUALIFICATIONS",
    "EXEMPTIONS", "ID_TYPES", "VERIFACTU_START", "MACRODATA_THRESHOLD", "amount_text",
]

#: L2 — TipoFactura.
INVOICE_TYPES: dict[str, str] = {
    "F1": "Factura (art. 6, 7.2 y 7.3 del RD 1619/2012)",
    "F2": "Factura simplificada y facturas sin identificación del destinatario art. 6.1.d) RD 1619/2012",
    "F3": "Factura emitida en sustitución de facturas simplificadas facturadas y declaradas",
    "R1": "Factura rectificativa (error fundado en derecho y art. 80 Uno, Dos y Seis LIVA)",
    "R2": "Factura rectificativa (art. 80.3)",
    "R3": "Factura rectificativa (art. 80.4)",
    "R4": "Factura rectificativa (resto)",
    "R5": "Factura rectificativa en facturas simplificadas",
}
#: L3 — TipoRectificativa.
CORRECTION_TYPES: dict[str, str] = {"S": "Por sustitución", "I": "Por diferencias"}
#: L1 — Impuesto.
TAXES: dict[str, str] = {
    "01": "Impuesto sobre el Valor Añadido (IVA)",
    "02": "Impuesto sobre la Producción, los Servicios y la Importación (IPSI) de Ceuta y Melilla",
    "03": "Impuesto General Indirecto Canario (IGIC)",
    "05": "Otros",
}
#: L8A — ClaveRegimen where the tax is IVA. The schema also admits 21, which
#: the validations document reserves to IGIC.
REGIMES_IVA: dict[str, str] = {
    "01": "Operación de régimen general",
    "02": "Exportación",
    "03": "Régimen especial de bienes usados, objetos de arte, antigüedades y objetos de colección",
    "04": "Régimen especial del oro de inversión",
    "05": "Régimen especial de las agencias de viajes",
    "06": "Régimen especial grupo de entidades en IVA (nivel avanzado)",
    "07": "Régimen especial del criterio de caja",
    "08": "Operaciones sujetas al IPSI / IGIC",
    "09": "Agencias de viaje mediadoras en nombre y por cuenta ajena (D.A. 4ª RD 1619/2012)",
    "10": "Cobros por cuenta de terceros",
    "11": "Operaciones de arrendamiento de local de negocio",
    "14": "Factura con IVA pendiente de devengo en certificaciones de obra a una Administración Pública",
    "15": "Factura con IVA pendiente de devengo en operaciones de tracto sucesivo",
    "17": "Operación acogida a los regímenes OSS e IOSS",
    "18": "Recargo de equivalencia",
    "19": "Régimen especial de agricultura, ganadería y pesca (REAGYP)",
    "20": "Régimen simplificado",
}
#: L9 — CalificacionOperacion.
OPERATION_QUALIFICATIONS: dict[str, str] = {
    "S1": "Sujeta y no exenta, sin inversión del sujeto pasivo",
    "S2": "Sujeta y no exenta, con inversión del sujeto pasivo",
    "N1": "No sujeta (artículos 7, 14, otros)",
    "N2": "No sujeta por reglas de localización",
}
#: L10 — OperacionExenta (E7 and E8 exist only for IGIC).
EXEMPTIONS: dict[str, str] = {
    "E1": "Exenta por el artículo 20", "E2": "Exenta por el artículo 21",
    "E3": "Exenta por el artículo 22", "E4": "Exenta por los artículos 23 y 24",
    "E5": "Exenta por el artículo 25", "E6": "Exenta por otros",
}
#: L7 — IDType of a foreign identifier.
ID_TYPES: dict[str, str] = {
    "02": "NIF-IVA", "03": "Pasaporte",
    "04": "Documento oficial de identificación del país de residencia",
    "05": "Certificado de residencia", "06": "Otro documento probatorio", "07": "No censado",
}

#: «La FechaExpedicionFactura no debe ser inferior a 28/10/2024 (fecha de
#: entrada en vigor de la Orden Ministerial de VERI*FACTU)» — validations 3.1.3.
VERIFACTU_START = date(2024, 10, 28)
#: ``Macrodato`` is mandatory from this amount (absolute value) — validations 3.1.3.10.
MACRODATA_THRESHOLD = Decimal("100000000")

#: TipoImpositivo the AEAT admits for IVA with CalificacionOperacion S1, and
#: the windows in which the temporary rates were in force (validations 15.1).
_IVA_RATES = {Decimal(r) for r in ("0", "4", "10", "21")}
_IVA_TEMPORARY = {
    Decimal("5"): (date(2022, 7, 1), date(2024, 9, 30)),
    Decimal("2"): (date(2024, 10, 1), date(2024, 12, 31)),
    Decimal("7.5"): (date(2024, 10, 1), date(2024, 12, 31)),
}
#: TipoRecargoEquivalencia admitted for each TipoImpositivo (validations 15.3).
_SURCHARGES: dict[Decimal, set[Decimal]] = {
    Decimal("21"): {Decimal("5.2"), Decimal("1.75")},
    Decimal("10"): {Decimal("1.4")},
    Decimal("4"): {Decimal("0.5")},
}
_SURCHARGES_TEMPORARY: dict[Decimal, tuple[Decimal, date, date]] = {
    Decimal("7.5"): (Decimal("1"), date(2024, 10, 1), date(2024, 12, 31)),
    Decimal("2"): (Decimal("0.26"), date(2024, 10, 1), date(2024, 12, 31)),
    Decimal("0"): (Decimal("0"), date(2023, 1, 1), date(2024, 9, 30)),
}

#: Characters the AEAT refuses in NumSerieFactura (validations 3.1.3.1).
_FORBIDDEN_IN_NUMBER = set("\"'<>=")


def amount_text(value: Decimal) -> str:
    """An ``ImporteSgn12.2`` value as written in the XML **and** in the
    fingerprint: two decimals, sign only when negative. The two must be the
    same string — the AEAT recomputes the hash from what it received."""
    return f"{q2(value):.2f}"


def _rate_text(value: Decimal) -> str:
    """``Tipo2.2``: up to three integer digits and two decimals."""
    return f"{q2(value):.2f}"


def _date_text(value: date) -> str:
    return value.strftime("%d-%m-%Y")


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(
            "VERI*FACTU: FechaHoraHusoGenRegistro vuole il fuso orario (datetime aware): "
            "l'ora senza fuso non dice quando il registro è nato")
    return value.isoformat(timespec="seconds")


def _check_nif(value: str, where: str) -> str:
    nif = (value or "").strip().upper()
    if len(nif) != 9 or not (nif.isascii() and nif.isalnum()):
        raise ValidationError(f"VERI*FACTU: {where}: NIF non valido (9 lettere e cifre)")
    return nif


def _check_text(value: str | None, max_len: int, where: str) -> str:
    text = xml_text(value or "").strip()
    if not text:
        raise ValidationError(f"VERI*FACTU: {where} mancante")
    if len(text) > max_len:
        raise ValidationError(f"VERI*FACTU: {where} oltre {max_len} caratteri")
    return text


@dataclass(frozen=True)
class InvoiceId:
    """``IDFactura``: issuer NIF + series and number + issue date. The unique
    key of a record at the AEAT."""

    issuer_nif: str
    number: str
    issue_date: date

    def __post_init__(self) -> None:
        object.__setattr__(self, "issuer_nif", _check_nif(self.issuer_nif, "IDEmisorFactura"))
        number = (self.number or "").strip()
        if not 1 <= len(number) <= 60:
            raise ValidationError(
                f"VERI*FACTU: NumSerieFactura di {len(number)} caratteri (da 1 a 60)")
        bad = {ch for ch in number if not 32 <= ord(ch) <= 126} | (set(number) & _FORBIDDEN_IN_NUMBER)
        if bad:
            raise ValidationError(
                f"VERI*FACTU: NumSerieFactura '{number}' contiene caratteri non ammessi "
                f"{sorted(bad)} (ASCII 32–126 senza \" ' < > =)")
        object.__setattr__(self, "number", number)

    def to_dict(self) -> dict[str, str]:
        return {"issuer_nif": self.issuer_nif, "number": self.number,
                "issue_date": self.issue_date.isoformat()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InvoiceId:
        return cls(data["issuer_nif"], data["number"], date.fromisoformat(data["issue_date"]))


@dataclass(frozen=True)
class ForeignId:
    """``IDOtro``: an identifier that is not a Spanish NIF. ``id_type`` is an
    L7 code (02 VAT number, 03 passport, …)."""

    id_type: str
    id: str
    country: str | None = None


@dataclass(frozen=True)
class Counterparty:
    """``PersonaFisicaJuridicaType``: a name and exactly one identifier."""

    name: str
    nif: str | None = None
    foreign: ForeignId | None = None

    def __post_init__(self) -> None:
        if (self.nif is None) == (self.foreign is None):
            raise ValidationError(
                "VERI*FACTU: la controparte vuole un NIF oppure un IDOtro, uno solo")


@dataclass(frozen=True)
class SoftwareInfo:
    """``SistemaInformatico``: who produced the billing software and which
    installation generated the record. These are the facts the producer
    states in its *declaración responsable*; the package only writes them.

    ``verifactu_only`` (``TipoUsoPosibleSoloVerifactu``) defaults to True: this
    package implements the VERI*FACTU mode only — no event log, no signed
    records — and a system built on it alone can only work that way.
    """

    producer_name: str
    name: str
    system_id: str
    version: str
    installation_number: str
    producer_nif: str | None = None
    producer_foreign: ForeignId | None = None
    verifactu_only: bool = True
    multi_taxpayer: bool = False
    multiple_taxpayers: bool = False

    def __post_init__(self) -> None:
        if (self.producer_nif is None) == (self.producer_foreign is None):
            raise ValidationError("VERI*FACTU: il produttore vuole un NIF oppure un IDOtro")
        if self.producer_nif is not None:
            object.__setattr__(self, "producer_nif", _check_nif(self.producer_nif, "produttore"))
        sid = self.system_id
        if not (len(sid) == 2 and all(ch.isdigit() or ("A" <= ch <= "Z") for ch in sid)):
            raise ValidationError(
                f"VERI*FACTU: IdSistemaInformatico '{sid}' (due caratteri, lettere "
                "maiuscole senza Ñ o cifre)")
        _check_text(self.producer_name, 120, "NombreRazon del produttore")
        _check_text(self.name, 30, "NombreSistemaInformatico")
        _check_text(self.version, 50, "Version")
        _check_text(self.installation_number, 100, "NumeroInstalacion")


@dataclass(frozen=True)
class TaxLine:
    """One ``DetalleDesglose``: a tax, a regime and an operation qualification
    — or an exemption — over a base.

    For an ordinary taxed line pass ``base``, ``rate`` and ``amount`` and keep
    the defaults (IVA, regime 01, S1). An exempt line sets ``exemption`` (E1–E6)
    and leaves ``operation``, ``rate`` and ``amount`` empty; a non-subject line
    sets ``operation`` to N1 or N2 and no rate.
    """

    base: Decimal
    rate: Decimal | None = None
    amount: Decimal | None = None
    tax: str = "01"
    regime: str | None = "01"
    operation: str | None = "S1"
    exemption: str | None = None
    surcharge_rate: Decimal | None = None
    surcharge_amount: Decimal | None = None
    base_at_cost: Decimal | None = None

    def __post_init__(self) -> None:
        for name in ("base", "rate", "amount", "surcharge_rate", "surcharge_amount", "base_at_cost"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, D(value))
        if self.exemption is not None:
            object.__setattr__(self, "operation", None)

    @property
    def total_tax(self) -> Decimal:
        return q2((self.amount or Decimal("0")) + (self.surcharge_amount or Decimal("0")))


@dataclass(frozen=True)
class PreviousRecord:
    """``RegistroAnterior``: what the next record needs of the last one. This is
    the state the host persists between two records."""

    invoice: InvoiceId
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {"invoice": self.invoice.to_dict(), "fingerprint": self.fingerprint}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PreviousRecord:
        return cls(InvoiceId.from_dict(data["invoice"]), data["fingerprint"])


@dataclass(frozen=True)
class InvoiceRecord:
    """``RegistroAlta``. Build it with :func:`invoice_record` (or
    :func:`~einvoice.verifactu.record_for_invoice`), which computes the totals
    and the fingerprint; the dataclass is frozen so they cannot drift apart."""

    invoice: InvoiceId
    issuer_name: str
    invoice_type: str
    description: str
    breakdown: tuple[TaxLine, ...]
    total_tax: Decimal
    total_amount: Decimal
    previous: PreviousRecord | None
    software: SoftwareInfo
    generated_at: datetime
    fingerprint: str
    recipients: tuple[Counterparty, ...] = ()
    correction_type: str | None = None
    corrected: tuple[InvoiceId, ...] = ()
    replaced: tuple[InvoiceId, ...] = ()
    corrected_base: Decimal | None = None
    corrected_tax: Decimal | None = None
    corrected_surcharge: Decimal | None = None
    operation_date: date | None = None
    simplified_art_7273: bool = False
    no_recipient_art_61d: bool = False
    macrodata: bool = False
    issued_by: str | None = None
    third_party: Counterparty | None = None
    coupon: bool = False
    external_ref: str | None = None
    amendment: bool = False
    previous_rejection: str | None = None
    agreement_number: str | None = None
    system_agreement_id: str | None = None

    @property
    def link(self) -> PreviousRecord:
        """What the next record of this installation chains to."""
        return PreviousRecord(self.invoice, self.fingerprint)


@dataclass(frozen=True)
class CancellationRecord:
    """``RegistroAnulacion``. Build it with :func:`cancellation_record`."""

    invoice: InvoiceId
    previous: PreviousRecord | None
    software: SoftwareInfo
    generated_at: datetime
    fingerprint: str
    external_ref: str | None = None
    no_previous_record: bool = False
    previous_rejection: bool = False
    generated_by: str | None = None
    generator: Counterparty | None = None

    @property
    def link(self) -> PreviousRecord:
        return PreviousRecord(self.invoice, self.fingerprint)


# ── the fingerprint ────────────────────────────────────────────────────────


def fingerprint_input(record: InvoiceRecord | CancellationRecord | dict[str, Any]) -> str:
    """The exact string the SHA-256 is computed over.

    Exposed because it is what one compares, field by field, when the AEAT
    answers 2000 («el cálculo de la huella suministrada es incorrecta»).
    """
    if isinstance(record, dict):
        fields = record
    elif isinstance(record, InvoiceRecord):
        fields = {
            "IDEmisorFactura": record.invoice.issuer_nif,
            "NumSerieFactura": record.invoice.number,
            "FechaExpedicionFactura": _date_text(record.invoice.issue_date),
            "TipoFactura": record.invoice_type,
            "CuotaTotal": amount_text(record.total_tax),
            "ImporteTotal": amount_text(record.total_amount),
            "Huella": record.previous.fingerprint if record.previous else "",
            "FechaHoraHusoGenRegistro": _timestamp(record.generated_at),
        }
    else:
        fields = {
            "IDEmisorFacturaAnulada": record.invoice.issuer_nif,
            "NumSerieFacturaAnulada": record.invoice.number,
            "FechaExpedicionFacturaAnulada": _date_text(record.invoice.issue_date),
            "Huella": record.previous.fingerprint if record.previous else "",
            "FechaHoraHusoGenRegistro": _timestamp(record.generated_at),
        }
    # «eliminando los espacios al inicio y al final de cada valor»; an absent
    # value is the name followed by «=».
    return "&".join(f"{name}={str(value).strip()}" for name, value in fields.items())


def fingerprint(record: InvoiceRecord | CancellationRecord | dict[str, Any]) -> str:
    """SHA-256 of :func:`fingerprint_input`, 64 upper-case hex digits."""
    return hashlib.sha256(fingerprint_input(record).encode("utf-8")).hexdigest().upper()


# ── building records ───────────────────────────────────────────────────────


def _check_breakdown(lines: tuple[TaxLine, ...], when: date, invoice_type: str) -> None:
    if not 1 <= len(lines) <= 12:
        raise ValidationError(
            f"VERI*FACTU: il Desglose ha {len(lines)} righe (da 1 a 12)")
    for n, line in enumerate(lines, 1):
        where = f"Desglose riga {n}"
        if line.tax not in TAXES:
            raise ValidationError(f"VERI*FACTU: {where}: Impuesto '{line.tax}' (lista L1)")
        if line.exemption is not None:
            if line.exemption not in EXEMPTIONS and not (line.tax == "03" and line.exemption in ("E7", "E8")):
                raise ValidationError(f"VERI*FACTU: {where}: OperacionExenta '{line.exemption}'")
            if line.rate is not None or line.amount is not None or line.surcharge_rate is not None:
                raise ValidationError(
                    f"VERI*FACTU: {where}: un'operazione esente non porta aliquota né "
                    "quota (validazioni 15.5)")
            continue
        if line.operation not in OPERATION_QUALIFICATIONS:
            raise ValidationError(
                f"VERI*FACTU: {where}: CalificacionOperacion '{line.operation}' (S1, S2, N1, N2) "
                "oppure OperacionExenta")
        if line.tax == "01" and line.regime is not None and line.regime not in REGIMES_IVA:
            raise ValidationError(f"VERI*FACTU: {where}: ClaveRegimen '{line.regime}' (lista L8A)")
        if line.tax == "01" and line.regime is None:
            raise ValidationError(f"VERI*FACTU: {where}: con l'IVA la ClaveRegimen è obbligatoria")
        if line.operation in ("N1", "N2") and line.tax == "01" and (
                line.rate is not None or line.amount is not None
                or line.surcharge_rate is not None or line.surcharge_amount is not None):
            raise ValidationError(
                f"VERI*FACTU: {where}: un'operazione non soggetta non porta aliquota, quota "
                "né recargo (validazioni 15.4)")
        if line.operation == "S2":
            if invoice_type in ("F2", "R5"):
                raise ValidationError(
                    f"VERI*FACTU: {where}: l'inversione del soggetto passivo (S2) non è "
                    "ammessa su una fattura semplificata (validazioni 15.4)")
            if line.rate != 0 or line.amount != 0:
                raise ValidationError(
                    f"VERI*FACTU: {where}: con S2 TipoImpositivo e CuotaRepercutida sono 0")
        if line.operation == "S1":
            if line.rate is None or line.amount is None:
                raise ValidationError(f"VERI*FACTU: {where}: con S1 servono aliquota e quota")
            if line.tax == "01":
                _check_iva_rate(line, when, where)


def _check_iva_rate(line: TaxLine, when: date, where: str) -> None:
    rate = line.rate
    assert rate is not None
    window = _IVA_TEMPORARY.get(rate)
    if rate not in _IVA_RATES and not (window and window[0] <= when <= window[1]):
        raise ValidationError(
            f"VERI*FACTU: {where}: aliquota IVA {rate}% non ammessa alla data {when:%d/%m/%Y} "
            "(validazioni 15.1: 0, 4, 10, 21; 5, 2 e 7,5 solo nei periodi transitori)")
    if line.surcharge_rate is None:
        return
    allowed = set(_SURCHARGES.get(rate, set()))
    temporary = _SURCHARGES_TEMPORARY.get(rate)
    if temporary and temporary[1] <= when <= temporary[2]:
        allowed.add(temporary[0])
    if rate == Decimal("5"):
        allowed.add(Decimal("0.5") if when <= date(2022, 12, 31) else Decimal("0.62"))
    if line.surcharge_rate not in allowed:
        raise ValidationError(
            f"VERI*FACTU: {where}: recargo {line.surcharge_rate}% non ammesso con l'IVA al "
            f"{rate}% (validazioni 15.3)")


def invoice_record(
    invoice: InvoiceId,
    *,
    issuer_name: str,
    invoice_type: str,
    description: str,
    breakdown: list[TaxLine] | tuple[TaxLine, ...],
    previous: PreviousRecord | None,
    software: SoftwareInfo,
    generated_at: datetime,
    recipients: list[Counterparty] | tuple[Counterparty, ...] = (),
    correction_type: str | None = None,
    corrected: list[InvoiceId] | tuple[InvoiceId, ...] = (),
    replaced: list[InvoiceId] | tuple[InvoiceId, ...] = (),
    corrected_base: Decimal | None = None,
    corrected_tax: Decimal | None = None,
    corrected_surcharge: Decimal | None = None,
    operation_date: date | None = None,
    total_amount: Decimal | None = None,
    **options: Any,
) -> InvoiceRecord:
    """A ``RegistroAlta`` with its totals and its fingerprint.

    ``CuotaTotal`` is the sum of the quotas and surcharges, ``ImporteTotal``
    that plus the bases — the formula the AEAT checks (validations 16 and 17;
    a withholding is not part of the record, per the AEAT FAQ «Registros de
    facturación: alta»). Pass ``total_amount`` only for the regimes the AEAT
    exempts from that check (03, 05, 06, 08, 09), where the invoice total is
    not the sum of the breakdown.

    ``options`` are the remaining optional fields of :class:`InvoiceRecord`
    (``simplified_art_7273``, ``issued_by``, ``external_ref``, ``amendment``…).

    :raises ValidationError: a combination the AEAT rejects.
    """
    if invoice_type not in INVOICE_TYPES:
        raise ValidationError(f"VERI*FACTU: TipoFactura '{invoice_type}' (lista L2)")
    if invoice.issue_date < VERIFACTU_START:
        raise ValidationError(
            f"VERI*FACTU: data di emissione {invoice.issue_date:%d/%m/%Y} anteriore al "
            f"{VERIFACTU_START:%d/%m/%Y}, data di entrata in vigore dell'Orden HAC/1177/2024")
    corrective = invoice_type.startswith("R")
    if corrective and correction_type not in CORRECTION_TYPES:
        raise ValidationError(
            f"VERI*FACTU: {invoice_type}: TipoRectificativa obbligatorio, S (sostituzione) "
            "o I (differenze)")
    if not corrective and correction_type is not None:
        raise ValidationError("VERI*FACTU: TipoRectificativa solo per le rettificative (R1–R5)")
    if corrected and not corrective:
        raise ValidationError("VERI*FACTU: FacturasRectificadas solo con TipoFactura R1–R5")
    if replaced and invoice_type != "F3":
        raise ValidationError("VERI*FACTU: FacturasSustituidas solo con TipoFactura F3")
    substitution = correction_type == "S"
    if substitution and (corrected_base is None or corrected_tax is None):
        raise ValidationError(
            "VERI*FACTU: una rettificativa per sostituzione (S) vuole ImporteRectificacion "
            "(base e quota della fattura rettificata)")
    if not substitution and (corrected_base is not None or corrected_tax is not None):
        raise ValidationError("VERI*FACTU: ImporteRectificacion solo con TipoRectificativa S")
    recipients = tuple(recipients)
    if invoice_type in ("F2", "R5") and recipients:
        raise ValidationError(
            f"VERI*FACTU: {invoice_type} non ammette Destinatarios (validazioni 3.1.3.13)")
    if invoice_type not in ("F2", "R5") and not recipients:
        raise ValidationError(
            f"VERI*FACTU: {invoice_type} vuole almeno un destinatario (validazioni 3.1.3.13)")
    if len(recipients) > 1000:
        raise ValidationError("VERI*FACTU: al massimo 1000 destinatari")
    lines = tuple(breakdown)
    _check_breakdown(lines, operation_date or invoice.issue_date, invoice_type)
    issuer = _check_text(issuer_name, 120, "NombreRazonEmisor")
    text = _check_text(description, 500, "DescripcionOperacion")
    total_tax = q2(sum((ln.total_tax for ln in lines), Decimal("0")))
    if total_amount is None:
        total_amount = q2(sum((ln.base + ln.total_tax for ln in lines), Decimal("0")))
    total_amount = q2(total_amount)
    options.setdefault("macrodata", abs(total_amount) >= MACRODATA_THRESHOLD)
    draft = InvoiceRecord(
        invoice=invoice, issuer_name=issuer, invoice_type=invoice_type, description=text,
        breakdown=lines, total_tax=total_tax, total_amount=total_amount, previous=previous,
        software=software, generated_at=generated_at, fingerprint="", recipients=recipients,
        correction_type=correction_type, corrected=tuple(corrected), replaced=tuple(replaced),
        corrected_base=None if corrected_base is None else q2(corrected_base),
        corrected_tax=None if corrected_tax is None else q2(corrected_tax),
        corrected_surcharge=None if corrected_surcharge is None else q2(corrected_surcharge),
        operation_date=operation_date, **options,
    )
    _check_options(draft)
    return _with_fingerprint(draft)


def _check_options(record: InvoiceRecord) -> None:
    if record.simplified_art_7273 and record.invoice_type not in ("F1", "F3", "R1", "R2", "R3", "R4"):
        raise ValidationError("VERI*FACTU: FacturaSimplificadaArt7273 solo con F1, F3, R1–R4")
    if record.no_recipient_art_61d and record.invoice_type not in ("F2", "R5"):
        raise ValidationError("VERI*FACTU: FacturaSinIdentifDestinatarioArt61d solo con F2 o R5")
    if record.coupon and record.invoice_type not in ("R1", "R5"):
        raise ValidationError("VERI*FACTU: Cupon solo con R1 o R5")
    if record.issued_by not in (None, "D", "T"):
        raise ValidationError("VERI*FACTU: EmitidaPorTerceroODestinatario è D o T")
    if (record.issued_by == "T") != (record.third_party is not None):
        raise ValidationError("VERI*FACTU: il blocco Tercero va con EmitidaPorTerceroODestinatario T")
    if record.previous_rejection not in (None, "N", "S", "X"):
        raise ValidationError("VERI*FACTU: RechazoPrevio è N, S o X")
    if record.previous_rejection in ("S", "X") and not record.amendment:
        raise ValidationError(
            "VERI*FACTU: RechazoPrevio S o X solo con Subsanacion S (validazioni 3.1.3.2)")
    if record.external_ref is not None:
        _check_text(record.external_ref, 60, "RefExterna")


def _with_fingerprint(record: Any) -> Any:
    import dataclasses

    return dataclasses.replace(record, fingerprint=fingerprint(record))


def cancellation_record(
    invoice: InvoiceId,
    *,
    previous: PreviousRecord | None,
    software: SoftwareInfo,
    generated_at: datetime,
    external_ref: str | None = None,
    no_previous_record: bool = False,
    previous_rejection: bool = False,
    generated_by: str | None = None,
    generator: Counterparty | None = None,
) -> CancellationRecord:
    """A ``RegistroAnulacion`` with its fingerprint.

    ``no_previous_record`` cancels an invoice whose registration never reached
    the AEAT; ``previous_rejection`` re-sends a cancellation the AEAT refused.
    """
    if generated_by not in (None, "E", "D", "T"):
        raise ValidationError("VERI*FACTU: GeneradoPor è E, D o T")
    if (generated_by is None) != (generator is None):
        raise ValidationError("VERI*FACTU: GeneradoPor e Generador vanno insieme")
    if external_ref is not None:
        _check_text(external_ref, 60, "RefExterna")
    draft = CancellationRecord(
        invoice=invoice, previous=previous, software=software, generated_at=generated_at,
        fingerprint="", external_ref=external_ref, no_previous_record=no_previous_record,
        previous_rejection=previous_rejection, generated_by=generated_by, generator=generator,
    )
    return _with_fingerprint(draft)


@dataclass
class Chain:
    """The last record of one installation, kept by the host.

    A convenience around :class:`PreviousRecord` for code that builds records
    in a loop. **It is not persistence**: store :attr:`last` (``to_dict()``) in
    the same transaction that stores the record, and rebuild the chain from
    it — a chain kept only in memory restarts from «primer registro» after a
    deploy, which the AEAT flags (code 2007).
    """

    last: PreviousRecord | None = None
    records: list[InvoiceRecord | CancellationRecord] = field(default_factory=list)

    def append(self, record: InvoiceRecord | CancellationRecord) -> None:
        previous = record.previous.fingerprint if record.previous else None
        expected = self.last.fingerprint if self.last else None
        if previous != expected:
            raise ValidationError(
                "VERI*FACTU: il registro non segue l'ultimo della catena (Huella del "
                "registro anteriore diversa): costruirlo da chain.last")
        self.records.append(record)
        self.last = record.link
