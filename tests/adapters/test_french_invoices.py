"""A una fattura fra imprese francesi manca qualcosa: chi la manda lo sa prima della piattaforma.

Le regole sono quelle di FNFE-MPE, versione 1.4.0.4, in https://github.com/fnfempe/France_RFE
(``BR-FR-Flux2-Schematron-UBL.sch`` e ``-CII.sch``), lette il 2026-12-26. Le due fatture complete sono quelle
di ``test_adapter_esker.py``, che vengono dagli esempi di quel repertorio. Esker non manda una fattura
incompleta; le altre la mandano, con un avviso.
"""
from __future__ import annotations

import asyncio
import warnings
from typing import Any

import pytest
from test_adapter_esker import CII, UBL

from einvoice import get_renderer
from einvoice.errors import EInvoiceWarning
from einvoice.formats.base import RenderedDocument
from einvoice.parsing import parse_invoice
from einvoice.transport import transport_for_provider
from einvoice.transport.adapters._french_invoice import french_invoice_in, refusals, warn_of_refusals
from wire_tools import sale

PLATFORMS = ("docaposte", "iopole", "pennylane")
_SELLER_VAT, _BUYER_VAT = "FR88100000009", "FR37200000008"


def _file(content: str) -> RenderedDocument:
    return RenderedDocument("ubl", content.encode(), "application/xml", "facture.xml")


def _without(content: str, *parts: tuple[str, str]) -> bytes:
    for before, after in parts:
        assert before in content
        content = content.replace(before, after)
    return content.encode()


def _told(provider: str, rendered: RenderedDocument, invoice: Any) -> list[str]:
    """Gli avvisi di un invio nel simulatore."""
    transport = transport_for_provider(provider, environment="simulator")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(transport.transmit(rendered, invoice))
    return [str(one.message) for one in caught if issubclass(one.category, EInvoiceWarning)]


@pytest.mark.parametrize("provider", PLATFORMS)
def test_a_platform_that_checks_later_warns_before(provider):
    """La UBL di Peppol, com'è di norma, in Francia non basta: l'avviso dice che cosa le manca."""
    invoice = parse_invoice(UBL.encode())
    invoice.causale = None
    [told] = _told(provider, get_renderer("ubl").render(invoice), invoice)
    assert "«cadre de facturation»" in told and "BR-FR-08" in told
    assert all(f"la nota {code}" in told for code in ("PMT", "PMD", "AAB"))
    assert "SIREN" not in told and "indirizzo" not in told, "ci sono"
    assert "F202500003" not in told and "100000009" not in told, "un avviso non dice di chi è la fattura"


@pytest.mark.parametrize("provider", PLATFORMS)
@pytest.mark.parametrize("content", [UBL, CII], ids=["ubl", "cii"])
def test_a_complete_invoice_leaves_in_silence(provider, content):
    assert _told(provider, _file(content), parse_invoice(UBL.encode())) == []


@pytest.mark.parametrize("provider", PLATFORMS)
def test_an_invoice_of_another_country_is_not_judged(provider):
    assert _told(provider, *sale(renderer="ubl")) == []


def test_sovos_warns_of_what_it_would_refuse_later():
    """Senza il «cadre» Sovos non parte: di ciò che manca d'altro avvisa."""
    content = UBL.replace("<cbc:Note>#PMT#Indemnité forfaitaire : 40 €.</cbc:Note>", "")
    transport = transport_for_provider("sovos", environment="simulator", company_id=_SELLER_VAT)
    with pytest.warns(EInvoiceWarning, match=r"Sovos: .* manca la nota PMT"):
        asyncio.run(transport.transmit(_file(content), parse_invoice(UBL.encode())))


@pytest.mark.parametrize("content", [UBL, CII], ids=["ubl", "cii"])
def test_who_buys_is_a_company_or_a_person(content):
    """Un privato non ha SIREN né partita IVA, e le regole fra imprese non lo riguardano."""
    buyer = french_invoice_in(content.encode()).buyer
    assert buyer.is_french_company and buyer.siren == "200000008"
    person = _without(content, *(((_BUYER_VAT, ""),) if _BUYER_VAT in content else ()), ("200000008", "000"),
                      ("S1</", "urn:altro</"))
    read = french_invoice_in(person)
    assert not read.buyer.is_french_company and refusals(read)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warn_of_refusals("Piattaforma", person)


def test_a_vat_number_is_enough_to_know_a_company():
    bare = _without(UBL, ('<cbc:EndpointID schemeID="0225">200000008</cbc:EndpointID>', ""),
                    ('<cbc:CompanyID schemeID="0002">200000008</cbc:CompanyID>', ""))
    buyer = french_invoice_in(bare).buyer
    assert (buyer.siren, buyer.vat, buyer.is_french_company) == ("", _BUYER_VAT, True)
    with pytest.warns(EInvoiceWarning, match="indirizzo elettronico di chi compra"):
        warn_of_refusals("Piattaforma", bare)


@pytest.mark.parametrize("content", [b"%PDF-1.7 vuoto", b"PK\x03\x04", b"<altro/>", b"non e' un XML"])
def test_a_file_that_is_not_an_invoice_is_left_to_the_platform(content):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warn_of_refusals("Piattaforma", content)


def test_the_seller_vat_is_read_too():
    assert french_invoice_in(UBL.encode()).seller.vat == _SELLER_VAT
