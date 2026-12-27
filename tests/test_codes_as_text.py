"""I codici come li tiene un database: «N4», «TD04», «MP05» scritti come testo.

Un gestionale salva i codici come stringhe. Il modello li accettava e poi si
fermava a metà della resa con ``'str' object has no attribute 'value'``, a numero
già assegnato. Ora valgono come la voce dell'elenco, e un codice che non esiste si
ferma quando l'oggetto nasce.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from einvoice import (
    Address,
    CommercialDocument,
    DeliveryLine,
    DeliveryNote,
    Deposit,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    ProForma,
    ReceiptPayment,
    TransmissionFormat,
    TransportDetails,
    VatExigibility,
    VatNature,
    Voucher,
    WithholdingTax,
    document_pdf,
    get_renderer,
    next_statuses,
)
from einvoice.enums import Freight, TransportBy, TransportReason, WithholdingType
from einvoice.errors import ValidationError
from einvoice.models import SocialSecurityFund
from einvoice.pos import VatDepartment
from einvoice.rates import ProductCategory
from einvoice.variations import VariationReason

SELLER = Party(name="Officina Prova Srl", vat_number="12345670017",
               address=Address("Via Roma 1", "10100", "Torino", "TO", "IT"))
BUYER = Party(name="Cliente Srl", vat_number="00488410010",
              address=Address("Via Po 2", "10100", "Torino", "TO", "IT"))
DAY = date(2026, 12, 1)


def _invoice(**changes) -> Invoice:
    return Invoice(**{"number": "1/2026", "date": DAY, "seller": SELLER, "buyer": BUYER,
                      "lines": [LineItem("Visita", 1, 100, 0, nature=VatNature.EXEMPT)],
                      **changes})


#: Un campo scritto con il codice e lo stesso campo con la voce dell'elenco.
SAME = {
    "natura della riga": (
        {"lines": [LineItem("Visita", 1, 100, 0, nature="N4")]}, {}),
    "tipo di documento": (
        {"document_type": "TD04"}, {"document_type": DocumentType.CREDIT_NOTE}),
    "formato di trasmissione": (
        {"transmission_format": "FPA12", "recipient_code": "ABC123"},
        {"transmission_format": TransmissionFormat.PA, "recipient_code": "ABC123"}),
    "esigibilità": (
        {"exigibility": "D"}, {"exigibility": VatExigibility.DEFERRED}),
    "modalità di pagamento": (
        {"payments": [Payment(means="MP08", amount="102.00", due_date=DAY)]},
        {"payments": [Payment(means=PaymentMeans.CARD, amount=Decimal("102.00"), due_date=DAY)]}),
    "ritenuta": (
        {"withholdings": [WithholdingTax(20, 20, kind="RT01")]},
        {"withholdings": [WithholdingTax(20, 20, kind=WithholdingType.NATURAL_PERSON)]}),
    "cassa": (
        {"funds": [SocialSecurityFund("TC22", 4, 4, nature="N4")]},
        {"funds": [SocialSecurityFund("TC22", 4, 4, nature=VatNature.EXEMPT)]}),
    "bollo e arrotondamento": (
        {"stamp_duty": "2.00", "rounding": "0.01"},
        {"stamp_duty": Decimal("2.00"), "rounding": Decimal("0.01")}),
}


@pytest.mark.parametrize("standard", ["fatturapa", "ubl", "cii"])
@pytest.mark.parametrize("name", SAME)
def test_a_code_as_text_renders_the_same_file(name, standard):
    texts, members = SAME[name]
    render = get_renderer(standard).render
    assert render(_invoice(**texts)).content == render(_invoice(**members)).content


def test_the_attributes_hold_the_members():
    line = LineItem("Visita", 1, 100, 0, nature="N4", category="medical_care")
    assert line.nature is VatNature.EXEMPT
    assert line.category is ProductCategory.MEDICAL_CARE
    assert _invoice(variation="insolvency").variation is VariationReason.INSOLVENCY
    assert DeliveryLine("Merce", 1, nature="N4").nature is VatNature.EXEMPT
    assert ProForma("1", DAY, SELLER, BUYER, [line],
                    document_type="TD02").document_type is DocumentType.ADVANCE
    assert VatDepartment(1, 0, "N4").nature is VatNature.EXEMPT
    transport = TransportDetails(reason="sale", by="recipient", freight="paid")
    assert (transport.reason, transport.by, transport.freight) == (
        TransportReason.SALE, TransportBy.RECIPIENT, Freight.PAID)


def test_a_delivery_note_with_the_reason_as_text_prints():
    note = DeliveryNote("1", DAY, SELLER, BUYER, [DeliveryLine("Merce", 1)],
                        transport=TransportDetails(reason="sale", by="sender"))
    assert document_pdf(note).startswith(b"%PDF")


@pytest.mark.parametrize("build, named", [
    (lambda: LineItem("Visita", 1, 100, 0, nature="N9"), "Natura.*'N9'.*N4"),
    (lambda: _invoice(document_type="TD99"), "documento.*'TD99'.*TD01"),
    (lambda: _invoice(document_type=None), "documento.*niente"),
    (lambda: Payment(means="contanti"), "pagamento.*'contanti'.*MP01"),
    (lambda: WithholdingTax(20, 20, kind="RT99"), "ritenuta.*'RT99'.*RT01"),
])
def test_a_code_that_does_not_exist_stops_at_once(build, named):
    with pytest.raises(ValidationError, match=f"(?is){named}"):
        build()


def test_an_empty_code_from_a_form_is_no_code():
    assert LineItem("Visita", 1, 100, 22, nature="").nature is None
    assert _invoice(exigibility="").exigibility is None
    assert Payment(means=None).means is None


@pytest.mark.parametrize("build, named", [
    (lambda: ReceiptPayment("contanti", 1), "pagamento.*'contanti'.*cash"),
    (lambda: CommercialDocument("1", DAY, [], kind="vendita"), "commerciale.*'vendita'.*sale"),
    (lambda: Deposit("1", DAY, 50, "caparra"), "caparra.*'caparra'.*confirmatory"),
    (lambda: Voucher("1", "regalo", 50, DAY), "buono.*'regalo'"),
    (lambda: next_statuses("preventivo", "draft"), "documento.*'preventivo'.*quote"),
])
def test_at_the_till_too_and_the_old_exception_still_catches_it(build, named):
    with pytest.raises(ValueError, match=f"(?is){named}") as caught:
        build()
    assert isinstance(caught.value, ValidationError)
