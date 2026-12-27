"""La prova generale: un documento d'esempio, dal file all'esito.

È ciò che sta dietro un pulsante «Prova adesso» accanto alle credenziali::

    transport = account.transport("test")
    rehearsal = await rehearse(transport, specimen_invoice(seller))
    rehearsal.ok          # il documento è arrivato e nessuno l'ha rifiutato
    rehearsal.steps       # scritto, inviato, e ogni passo della rete
    rehearsal.problem     # che cosa l'ha fermata

Non parte mai in produzione, e nemmeno dove non si sa che cosa c'è dietro l'indirizzo.
Un errore del fornitore o del documento non è un'eccezione: è :attr:`Rehearsal.problem`.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from itertools import islice, product
from typing import TYPE_CHECKING, Any

from ..enums import PaymentMeans, TransmissionFormat, VatNature
from ..errors import EInvoiceError, ProviderConfigError
from ..models import Address, Invoice, LineItem, Party, Payment
from .base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_EXPORTED,
    STATUS_NOT_DELIVERED,
    STATUS_REJECTED,
    SubmissionResult,
)
from .environment import Environment

if TYPE_CHECKING:
    from ..formats.base import InvoiceRenderer, RenderedDocument
    from .base import Transport

__all__ = ["Rehearsal", "RehearsalStep", "rehearse", "specimen_invoice", "specimen_tax_id", "RECIPIENTS"]

#: A chi è intestato il documento d'esempio.
RECIPIENTS = ("company", "consumer", "public_administration")

#: Gli stati dopo i quali la rete non dice altro.
_FINAL = frozenset({STATUS_ACCEPTED, STATUS_REJECTED, STATUS_NOT_DELIVERED, STATUS_ERROR})

#: Un numero per paese, di nessuno per quanto è possibile: ``#`` è una cifra e ``?`` una
#: lettera che si cercano finché il controllo formale del paese le accetta.
_SHAPES = {
    "AT": "U9999999#", "BE": "09999999##", "BG": "999999999", "CH": "CHE99999999#", "CY": "99999999X",
    "CZ": "99999999", "DE": "99999999#", "DK": "999999##", "EE": "99999999#", "ES": "B99999999",
    "FI": "999999##", "FR": "##99999999#", "GB": "9999999##", "GR": "99999999#", "HR": "9999999999#",
    "HU": "9999999#", "IE": "9999999?", "IT": "9999999888#", "LT": "999999999", "LU": "999999##",
    "LV": "99999999999", "MT": "99999999", "NL": "999999999B##", "PL": "99999999##", "PT": "9999999##",
    "RO": "99999999", "SE": "559999999#01", "SI": "999999##", "SK": "99999999##", "US": "999999999",
}
#: Dove l'indirizzo vuole anche la provincia.
_ADDRESSES = {"IT": Address("Via Verdi 9", "00100", "Roma", "RM"),
              "ES": Address("Calle Ejemplo 9", "28001", "Madrid", "Madrid", country="ES"),
              "RO": Address("Strada Exemplu 9", "400001", "Cluj-Napoca", "RO-CJ", country="RO")}


@dataclass(frozen=True)
class RehearsalStep:
    """Un passo: ``written``, ``sent``, poi quelli della rete con la loro sigla."""

    key: str
    status: str | None = None
    message: str = ""
    #: ISO 8601, dove la rete lo dice.
    at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Per JSON."""
        return {"key": self.key, "status": self.status, "message": self.message, "at": self.at}


@dataclass(frozen=True)
class Rehearsal:
    """Com'è andata la prova generale."""

    provider: str
    name: str
    #: ``sandbox`` (quello del fornitore) o ``simulator``.
    environment: str
    steps: tuple[RehearsalStep, ...] = ()
    #: L'ultimo stato conosciuto, una delle parole ``STATUS_*``.
    status: str | None = None
    #: La rete non dirà altro.
    final: bool = False
    #: Le regole non rispettate: quelle che ha trovato la rete simulata, o gli errori scritti
    #: nella ricevuta di scarto.
    findings: tuple[dict[str, Any], ...] = ()
    #: Che cosa ha fermato la prova.
    problem: str = ""
    filename: str | None = None
    #: Il file partito.
    document: bytes | None = field(default=None, repr=False)
    result: SubmissionResult | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        """Il documento è partito e nessuno l'ha rifiutato."""
        return not self.problem and self.status not in (None, STATUS_REJECTED, STATUS_ERROR)

    def to_dict(self) -> dict[str, Any]:
        """Per JSON, senza il file."""
        return {"provider": self.provider, "name": self.name, "environment": self.environment, "ok": self.ok,
                "status": self.status, "final": self.final, "problem": self.problem or None,
                "filename": self.filename, "steps": [step.to_dict() for step in self.steps],
                "findings": [dict(finding) for finding in self.findings]}


async def rehearse(transport: Transport, invoice: Invoice, *, renderer: InvoiceRenderer | None = None,
                   polls: int = 5, pause: float = 2.0) -> Rehearsal:
    """Scrive, manda e segue un documento, in prova.

    :param transport: costruito con ``environment="test"``, ``"sandbox"`` o ``"simulator"``.
    :param invoice: di norma :func:`specimen_invoice`. Il fornitore la riceve davvero, nel suo
        ambiente di prova.
    :param renderer: di norma quello del fornitore.
    :param polls: quante volte chiedere lo stato a un fornitore vero, ``pause`` secondi una
        dall'altra. Il simulatore ha già la risposta.
    :raises ProviderConfigError: il trasporto è in produzione, o non si sa dov'è.
    """
    gate, preset = transport._gate, transport.preset
    if not gate.known or gate.environment is Environment.PRODUCTION:
        raise ProviderConfigError(
            f"{gate.name}: una prova generale non si fa in produzione né dove l'ambiente non si conosce. "
            "Costruire il trasporto con environment='test'.")
    said = {"provider": preset.key if preset is not None else gate.name,
            "name": preset.name if preset is not None else gate.name, "environment": gate.environment.value}
    steps: list[RehearsalStep] = []
    rendered = result = None
    try:
        rendered = (renderer or _renderer_for(transport, invoice)).render(invoice)
        steps.append(RehearsalStep("written", message=rendered.filename))
        result = await transport.transmit(rendered, invoice)
        steps.append(RehearsalStep("sent", result.status, result.message or ""))
        told = await _follow(transport, result, polls, pause)
    except EInvoiceError as exc:
        return Rehearsal(**said, steps=tuple(steps), problem=str(exc), result=result, **_document(rendered))
    return Rehearsal(**said, steps=(*steps, *told[0]), status=told[1], final=told[2], findings=told[3],
                     result=result, **_document(rendered))


def _document(rendered: RenderedDocument | None) -> dict[str, Any]:
    return {} if rendered is None else {"filename": rendered.filename, "document": rendered.content}


def _renderer_for(transport: Transport, invoice: Invoice) -> InvoiceRenderer:
    from ..countries import renderer_for_country
    from .providers import renderer_for_provider

    preset = transport.preset
    if preset is None:
        return renderer_for_country(invoice.seller.country_code)
    own = transport._specimen_renderer(invoice)
    if own is not None:
        return own
    if preset.renderer != "verifactu":
        return renderer_for_provider(preset.key, invoice)
    from ..verifactu import SoftwareInfo

    # Un registro d'esempio: il primo della catena, di un programma che non esiste.
    return renderer_for_provider(preset.key, invoice, previous=None, software=SoftwareInfo(
        producer_name="Ejemplo", producer_nif=specimen_tax_id("ES"), name="Prueba", system_id="01",
        version="1", installation_number="1"))


async def _follow(transport: Transport, result: SubmissionResult, polls: int, pause: float,
                  ) -> tuple[list[RehearsalStep], str, bool, tuple[dict[str, Any], ...]]:
    """I passi dopo l'invio, l'ultimo stato, se è l'ultimo davvero, e i rilievi."""
    wire: Any = getattr(transport._gate, "_inner", None)
    found = result.provider_id
    if found and hasattr(wire, "report"):
        report = wire.report(found)
        steps = [RehearsalStep(event["key"], event["status"], event["message"], event["at"])
                 for event in report["events"]]
        return steps, steps[-1].status or result.status if steps else result.status, report["final"], tuple(
            report["findings"])
    steps, status = [], result.status
    for turn in range(max(0, polls) if found and status not in (*_FINAL, STATUS_EXPORTED) else 0):
        if turn:
            await asyncio.sleep(pause)
        state = await transport.fetch_status(str(found))
        if state.status != status:
            status = state.status
            steps.append(RehearsalStep(state.sdi_status or status, status, state.message or ""))
        if status in _FINAL or status == STATUS_DELIVERED:
            break
    why = await _reasons(transport, str(found)) if found and status == STATUS_REJECTED else ()
    return steps, status, status in _FINAL, why


async def _reasons(transport: Transport, provider_id: str) -> tuple[dict[str, Any], ...]:
    """I motivi di uno scarto, letti nella ricevuta di SdI: lo stato di molti fornitori è una
    parola sola. Vuoto dove le ricevute non si scaricano, o se non si riesce a leggerle."""
    found: list[dict[str, Any]] = []
    with contextlib.suppress(EInvoiceError):
        for evidence in await transport.fetch_evidence(provider_id):
            if evidence.kind == "receipt":
                found += [{"code": error.code, "message": error.description, "severity": "error",
                           **({"hint": error.suggestion} if error.suggestion else {})}
                          for error in evidence.sdi_receipt().errors]
    return tuple(found)


# ── il documento d'esempio ─────────────────────────────────────────────


def specimen_invoice(seller: Party, *, recipient: str = "company", buyer: Party | None = None,
                     number: str = "1/PROVA", on: date | None = None) -> Invoice:
    """Una fattura d'esempio di chi vende, a un cliente che non esiste.

    Una riga da 10,00 nella valuta e con l'aliquota ordinaria del suo paese, già pagata in
    contanti; senza IVA per chi è in un regime che non la addebita.

    :param number: un intero e un sezionale: è la forma che ogni fornitore accetta.
    :param recipient: uno di :data:`RECIPIENTS`.
    :param buyer: il cliente, al posto di quello d'esempio. Serve per un ente pubblico fuori
        dall'Italia, che ogni portale riconosce a modo suo.
    :raises ValueError: destinatario sconosciuto, o paese senza un cliente d'esempio.
    """
    from ..countries import profile_for

    if recipient not in RECIPIENTS:
        raise ValueError(f"recipient {recipient!r} sconosciuto: {', '.join(RECIPIENTS)}")
    country = (seller.country_code or "").upper()
    profile = profile_for(country)
    exempt = seller.tax_regime in ("RF02", "RF19") and country == "IT"
    rate = Decimal("0") if exempt or not profile.vat_rates else Decimal(profile.vat_rates[0])
    day = on or date.today()
    return Invoice(
        number=number, date=day, seller=seller, payments=[Payment(PaymentMeans.CASH, due_date=day)],
        buyer=buyer or _buyer(country, recipient), currency=profile.currency_hint,
        lines=[LineItem("Prova di trasmissione", Decimal("1"), Decimal("10"), rate,
                        nature=VatNature.NOT_SUBJECT if exempt else None)],
        transmission_format=(TransmissionFormat.PA if recipient == "public_administration"
                             else TransmissionFormat.PRIVATE))


def _buyer(country: str, recipient: str) -> Party:
    address = _address(country)
    if recipient == "consumer":
        return Party(name="Mario Rossi", address=address, country_code=country,
                     tax_code="RSSMRA80A01H501U" if country == "IT" else None)
    if recipient == "public_administration":
        if country != "IT":
            raise ValueError(f"Un ente pubblico d'esempio c'è solo per l'Italia, non per {country or '?'}: "
                             "indicare buyer.")
        return Party(name="Comune d'esempio", tax_code=specimen_tax_id("IT"), sdi_code="UFABCD",
                     address=address)
    return example_company("Cliente d'esempio", country)


def example_company(name: str, country: str, nth: int = 0) -> Party:
    """Un'azienda che non esiste, coi dati che servono a fatturare nel suo paese."""
    vat = specimen_tax_id(country, nth)
    company = Party(name=name, vat_number=vat, address=_address(country), country_code=country,
                    sdi_code="ABCDEFG" if country == "IT" else None)
    if country != "FR":
        return company
    # Il SIREN sono le ultime nove cifre della partita IVA, e da solo è un indirizzo della riforma (schema 0225).
    return replace(company, registration_number=vat[-9:], endpoint_id=vat[-9:], endpoint_scheme="0225")


def _address(country: str) -> Address:
    return _ADDRESSES.get(country) or Address("Example Street 9", "10115", "Example", country=country)


def specimen_tax_id(country: str, nth: int = 0) -> str:
    """Una partita IVA che il controllo formale del paese accetta, per provare. Non si sceglie
    fra quelle di qualcuno, ma nessuno può garantire che non sia mai stata assegnata.

    :param nth: 1 per una seconda, diversa: chi vende e chi compra non sono la stessa azienda.
    :raises ValueError: il paese non ha un profilo.
    """
    from ..countries import validate_tax_id

    code = (country or "").upper()
    shape = _SHAPES.get(code)
    if shape is None:
        raise ValueError(f"Nessuna partita IVA d'esempio per {country!r}.")
    valid = (number for nine in "98765" for number in _candidates(shape.replace("9", nine))
             if validate_tax_id(code, number))
    return next(islice(valid, nth, None))


def _candidates(shape: str) -> Iterator[str]:
    choices = {"#": "0123456789", "?": "ABCDEFGHIJKLMNOPQRSTUVW"}
    for letters in product(*(choices.get(mark, mark) for mark in shape)):
        yield "".join(letters)
