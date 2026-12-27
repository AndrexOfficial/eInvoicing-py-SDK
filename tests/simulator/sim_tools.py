"""Una fattura adatta a ogni fornitore e i trasporti veri col filo simulato."""
from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from functools import cache
from typing import Any

from einvoice import Invoice, Payment, PaymentMeans, get_renderer
from einvoice.countries import renderer_for_country
from einvoice.formats.base import RenderedDocument
from einvoice.simulator import SimulatedWire, simulated_providers, simulated_wire
from einvoice.transport import transport_for_provider
from einvoice.transport.base import Transport, TransportConfig
from einvoice.transport.presets import PROVIDER_PRESETS
from einvoice.transport.registry import get_transport, transport_class
from einvoice.verifactu import VerifactuRenderer
from test_ksef_schema import invoice as polish_invoice
from test_mock_environment import _eu, _it, _pa
from test_verifactu import AT, SOFTWARE
from test_verifactu import _invoice as spanish_invoice

START = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
SHAPES = simulated_providers()


#: Ogni preset che si può simulare e che un adattatore chiama. Dove il file lo consegna
#: una persona non ci sono richieste da provare (``test_sim_files``).
PROVIDERS = sorted(key for key in PROVIDER_PRESETS if SHAPES.get(key, "file") != "file")
#: Dove il file lo consegna una persona.
BY_HAND = sorted(key for key in PROVIDER_PRESETS if SHAPES.get(key) == "file")
#: Trasporti che si rifiutano di partire → quello che li ha sostituiti.
RETIRED = {"fattureincloud_xml": "fattureincloud"}
#: Un motivo di chi ne ha un elenco chiuso: Banqup, e la riforma francese.
REASONS = {"unifiedpost": "NON_COMPLIANT", "docaposte": "CMD_ERR", "esker": "CMD_ERR", "iopole": "CMD_ERR",
           "sovos": "CMD_ERR"}


def adapter(key: str, **options: Any) -> Transport:
    """L'adattatore di produzione, costruito dal preset."""
    replaced = RETIRED.get(PROVIDER_PRESETS[key].transport)
    if replaced:
        return get_transport(replaced, TransportConfig(name=key, **options))
    return transport_for_provider(key, **options)


def run(work: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(work)


def shape_of(key: str) -> str:
    return SHAPES[key]


def reads_status(key: str) -> bool:
    """Il fornitore pubblica una chiamata per rileggere lo stato. SdICoop avvisa,
    l'AEAT risponde subito, e un hub lo dichiara nel preset."""
    preset = PROVIDER_PRESETS[key]
    if preset.transport == "hub":
        return "status" in preset.supports or bool(preset.extra.get("status_path"))
    return shape_of(key) not in ("sdicoop", "verifactu")


def _country_of(key: str) -> str:
    """Un paese servito di cui le prove sanno fare una fattura."""
    known = [c for c in PROVIDER_PRESETS[key].countries if len(c) == 2 and c not in ("EU", "IT", "NO")]
    return known[0] if known else "DE"


@cache
def sale_for(key: str, *, public: bool = False, number: str = "107/A",
             attempt: int = 0) -> tuple[RenderedDocument, Invoice]:
    """Gli argomenti di ``transmit`` per questo fornitore. ``attempt`` è la stessa fattura,
    corretta: un altro testo e un altro nome di file."""
    corrected: dict[str, Any] = {"causale": f"Versione {attempt}"} if attempt else {}
    preset = PROVIDER_PRESETS.get(key)
    shape, renderer = shape_of(key), preset.renderer if preset else "ubl"
    if shape == "ksef":
        invoice = polish_invoice(number=number, **corrected)
        return get_renderer("ksef").render(invoice), invoice
    if shape == "verifactu":
        invoice = spanish_invoice(number=number, **corrected)
        return VerifactuRenderer(software=SOFTWARE, previous=None, generated_at=AT).render(invoice), invoice
    if renderer == "fatturapa" or key in ("hub", "fattureincloud"):
        invoice = (_pa if public else _it)(number=number, payments=[Payment()], **corrected)
        transmitter = transport_class(preset.transport).transmitter if preset else None
        # Il progressivo fa il nome del file: SdI scarta un nome già usato (00002).
        progressive = "".join(filter(str.isdigit, f"{attempt or ''}{number}")).zfill(5)
        return get_renderer("fatturapa", transmitter=transmitter,
                            progressivo_invio=progressive).render(invoice), invoice
    country = _country_of(key)
    invoice = replace(_eu(country), number=number, **corrected)
    if country == "NL":  # BR-NL-1: il numero della camera di commercio
        invoice.seller.registration_number = "12345678"
    if renderer == "facturae":  # la provincia è obbligatoria, e un bonifico vuole l'IBAN
        for party in (invoice.seller, invoice.buyer):
            party.address.province = "Madrid"
        invoice.payments = [Payment(PaymentMeans.CASH, due_date=invoice.date)]
    national = renderer_for_country(country, b2g=True)
    return (national if national.standard == renderer else get_renderer(renderer)).render(invoice), invoice


def simulated(key: str, scenario: Any = "auto", *, wire: SimulatedWire | None = None,
              **options: Any) -> tuple[Transport, SimulatedWire]:
    """L'adattatore di produzione e il fornitore simulato che ha davanti."""
    wire = wire or simulated_wire(key, scenario=scenario, **options)
    return adapter(key, wire=wire), wire


def send(transport: Transport, key: str, **sale: Any) -> Any:
    return run(transport.transmit(*sale_for(key, **sale)))
