"""Un registro di fatturazione e i controlli che l'AEAT ne fa.

Dalle «Validaciones y errores» v1.2.2, dalla «Descripción del servicio web»
v1.0.3 (allegato II) e da ``errores.properties`` dell'AEAT, letti il 2026-12-26:

====  ======================================================================
1108  l'emittente non è l'``ObligadoEmision`` dell'intestazione
1112  la data di emissione è nel futuro
3000  il registro c'è già
3002  si corregge o si annulla un registro che non c'è
2000  la ``Huella`` non è quella calcolata
2002  la ``Huella`` precedente non ha 64 caratteri
2003  la ``Huella`` precedente non è in esadecimale maiuscolo
2004  il registro è generato nel futuro (il margine non è pubblicato: un minuto)
2005  ``ImporteTotal`` non è la somma delle righe (margine 10 euro)
2006  ``CuotaTotal`` non è la somma delle righe (margine 10 euro)
2007  ``PrimerRegistro`` quando l'AEAT ne ha già di questo sistema
2008  la ``Huella`` precedente è quella del registro stesso
====  ======================================================================

I 1108, 1112 e 3000–3002 scartano il registro, i 2000 lo accettano con errori.
Gli altri codici si chiedono per nome (``rejected:1104``). Il 3001 non scatta da
solo: la documentazione non dice in quali casi.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from ...mock.days import fiscal_day
from .elements import child, text

__all__ = ["Record", "Verdict", "ERRORS", "describe", "read_record", "judge"]

ERRORS = {
    1100: "Valor o tipo incorrecto del campo.",
    1104: "El valor del campo NumSerieFactura es incorrecto.",
    1105: "El valor del campo FechaExpedicionFactura es incorrecto.",
    1108: "El NIF del IDEmisorFactura debe ser el mismo que el NIF del ObligadoEmision.",
    1109: "El NIF no está identificado en el censo de la AEAT.",
    1112: "El campo FechaExpedicionFactura es superior a la fecha actual.",
    2000: "El cálculo de la huella suministrada es incorrecta.",
    2002: "La longitud de huella del registro anterior no cumple con las especificaciones.",
    2003: "El contenido de la huella del registro anterior no cumple con las especificaciones.",
    2004: "El valor del campo FechaHoraHusoGenRegistro debe ser la fecha actual del sistema de la "
          "AEAT, admitiéndose un margen de error de: 60 segundos",
    2005: "El campo ImporteTotal tiene un valor incorrecto para el valor de los campos "
          "BaseImponibleOimporteNoSujeto, CuotaRepercutida y CuotaRecargoEquivalencia suministrados.",
    2006: "El campo CuotaTotal tiene un valor incorrecto para el valor de los campos "
          "CuotaRepercutida y CuotaRecargoEquivalencia suministrados.",
    2007: "No debe informarse como primer registro, existen facturas emitidas con el obligado "
          "emisión y el sistema informático actual.",
    2008: "El valor de la huella del registro anterior debe ser diferente a la huella del registro "
          "actual.",
    3000: "Registro de facturación duplicado.",
    3001: "El registro de facturación ya ha sido dado de baja.",
    3002: "No existe el registro de facturación.",
    3003: "El presentador no tiene los permisos necesarios para actualizar este registro de "
          "facturación.",
    3500: "Error técnico de base de datos: error en la integridad de la información.",
    3501: "Error técnico de base de datos.",
    4102: "El XML no cumple el esquema. Falta informar campo obligatorio.",
    4103: "Se ha producido un error inesperado al parsear el XML.",
    4104: "Error en la cabecera: el valor del campo NIF del bloque ObligadoEmision no está "
          "identificado.",
    4112: "El titular del certificado debe ser Obligado Emisión, Colaborador Social, Apoderado o "
          "Sucesor.",
    4113: "El XML no cumple con el esquema: se ha superado el límite permitido de registros para "
          "el bloque.",
    4134: "Servicio no activo.",
    4135: "Esta URL no puede ser utilizada mediante GET.",
}
_CLOCK_MARGIN = timedelta(seconds=60)
_TOTAL_MARGIN = Decimal("10.00")
#: I regimi per cui i totali non si confrontano con le righe (§3.1.3, 16 e 17).
_FREE_REGIMES = frozenset({"03", "05", "06", "08", "09"})


def describe(code: int) -> str:
    return ERRORS.get(code, f"Error {code} (testo in errores.properties dell'AEAT).")


@dataclass(frozen=True)
class Record:
    """Un ``RegistroAlta`` o ``RegistroAnulacion`` come arriva."""

    element: ElementTree.Element
    cancels: bool
    issuer: str
    number: str
    day: str

    @property
    def key(self) -> tuple[str, str, str]:
        """La chiave unica del registro: emittente, numero, data."""
        return self.issuer, self.number, self.day

    def value(self, *names: str) -> str:
        return text(self.element, *names)

    @property
    def system(self) -> tuple[str, str, str]:
        """Emittente e sistema di fatturazione: ogni coppia ha la sua catena."""
        return (self.issuer, self.value("SistemaInformatico", "IdSistemaInformatico"),
                self.value("SistemaInformatico", "NumeroInstalacion"))

    def fingerprint(self) -> str:
        """La ``Huella`` ricalcolata, campo per campo, da ciò che è scritto."""
        suffix = "Anulada" if self.cancels else ""
        names = [("IDEmisorFactura" + suffix, self.issuer), ("NumSerieFactura" + suffix, self.number),
                 ("FechaExpedicionFactura" + suffix, self.day)]
        if not self.cancels:
            names += [(name, self.value(name)) for name in (
                "TipoFactura", "CuotaTotal", "ImporteTotal")]
        names += [("Huella", self.value("Encadenamiento", "RegistroAnterior", "Huella")),
                  ("FechaHoraHusoGenRegistro", self.value("FechaHoraHusoGenRegistro"))]
        joined = "&".join(f"{name}={value}" for name, value in names)
        return hashlib.sha256(joined.encode()).hexdigest().upper()


@dataclass(frozen=True)
class Verdict:
    """Cosa dice l'AEAT di un registro."""

    #: ``Correcto``, ``AceptadoConErrores``, ``Incorrecto``.
    status: str = "Correcto"
    code: int | None = None

    @property
    def accepted(self) -> bool:
        return self.status != "Incorrecto"

    @classmethod
    def of(cls, code: int | None) -> Verdict:
        if code is None:
            return cls()
        return cls("AceptadoConErrores" if 2000 <= code <= 2009 else "Incorrecto", code)


def read_record(holder: ElementTree.Element) -> Record | None:
    """Il registro dentro un ``RegistroFactura``; ``None`` se manca la chiave."""
    for name, suffix in (("RegistroAlta", ""), ("RegistroAnulacion", "Anulada")):
        element = child(holder, name)
        if element is None:
            continue
        issuer, number, day = (text(element, "IDFactura", field + suffix) for field in (
            "IDEmisorFactura", "NumSerieFactura", "FechaExpedicionFactura"))
        if issuer and number and day and text(element, "Huella"):
            return Record(element, bool(suffix), issuer, number, day)
    return None


def _amount(value: str) -> Decimal:
    try:
        return Decimal(value or "0")
    except InvalidOperation:
        return Decimal(0)


def _wrong_total(record: Record) -> int | None:
    breakdown = child(record.element, "Desglose")
    lines = [] if breakdown is None else list(breakdown)
    if any(text(line, "ClaveRegimen") in _FREE_REGIMES for line in lines):
        return None
    tax = sum((_amount(text(line, name)) for line in lines for name in (
        "CuotaRepercutida", "CuotaRecargoEquivalencia")), Decimal(0))
    base = sum((_amount(text(line, "BaseImponibleOimporteNoSujeto")) for line in lines), Decimal(0))
    if abs(_amount(record.value("ImporteTotal")) - base - tax) > _TOTAL_MARGIN:
        return 2005
    return 2006 if abs(_amount(record.value("CuotaTotal")) - tax) > _TOTAL_MARGIN else None


def _unknown_or_repeated(record: Record, exists: bool) -> int | None:
    """Il registro c'è quando non deve, o manca quando serve (allegato II, 9.1 e 9.2)."""
    if record.cancels:
        must_exist = record.value("SinRegistroPrevio") != "S"
    else:
        must_exist = record.value("Subsanacion") == "S" and record.value("RechazoPrevio") != "X"
    if exists and not must_exist:
        return 3000
    return 3002 if must_exist and not exists else None


def _chain_error(record: Record, system_known: bool) -> int | None:
    if record.value("Encadenamiento", "PrimerRegistro") == "S":
        return 2007 if system_known else None
    previous = record.value("Encadenamiento", "RegistroAnterior", "Huella")
    if len(previous) != 64:
        return 2002
    if not re.fullmatch(r"[0-9A-F]{64}", previous):
        return 2003
    return 2008 if previous == record.value("Huella") else None


def _day(value: str) -> date | None:
    try:
        return datetime.strptime(value, "%d-%m-%Y").date()
    except ValueError:
        return None


def judge(record: Record, taxpayer: str, *, exists: bool, system_known: bool,
          now: datetime) -> int | None:
    """Il primo errore del registro, o ``None``. Prima quelli che lo scartano."""
    day = _day(record.day)
    if record.issuer != taxpayer:
        return 1108
    if day is None:
        return 1105
    if day > fiscal_day(now):
        return 1112
    refused = _unknown_or_repeated(record, exists)
    if refused is not None:
        return refused
    if record.value("Huella") != record.fingerprint():
        return 2000
    chained = _chain_error(record, system_known)
    if chained is not None:
        return chained
    try:
        generated = datetime.fromisoformat(record.value("FechaHoraHusoGenRegistro"))
    except ValueError:
        return 2004
    if generated.tzinfo is None or generated - now > _CLOCK_MARGIN:
        return 2004
    return None if record.cancels else _wrong_total(record)
