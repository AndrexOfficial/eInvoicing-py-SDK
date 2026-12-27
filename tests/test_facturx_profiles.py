"""I profili ridotti di Factur-X: ognuno scrive solo quello per cui ha un posto.

BASIC non è EN 16931 con qualche campo vuoto: il suo schema quei campi non li ha, e un
file che ne porta uno è respinto per intero. Fino alla 0.12.1 bastava l'email del
cedente. Qui ogni file si confronta con gli elementi che lo schema ufficiale ammette,
nel loro ordine (``schemas/facturx/elements.json``).
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from einvoice import (
    Address,
    AllowanceCharge,
    ArticleCode,
    Attachment,
    BankAccount,
    DocumentReference,
    Invoice,
    LineItem,
    ManagementData,
    Party,
    Payment,
    PaymentMeans,
    VatNature,
    credit_note_for,
    parse_invoice,
    percent_discounts,
)
from einvoice.errors import RenderError
from einvoice.formats.cii import FACTURX_PROFILES, RAM, build_cii_xml
from einvoice.formats.ubl import build_ubl_xml
from einvoice.parsing import compare_declared_totals

ELEMENTS = json.loads((Path(__file__).parent / "schemas/facturx/elements.json").read_text(encoding="utf-8"))
NS = {"ram": RAM}
IBAN = "IT60X0542811101000000123456"
SELLER = Party(name="Ricambi Demo S.r.l.", vat_number="07643520567", tax_code="07643520567",
               address=Address("Via Prova 1", "24126", "Bergamo", "BG"), email="info@example.com",
               phone="035000000", contact_name="Ufficio vendite", registration_number="BG-123456")
BUYER = Party(name="Pièces Démo SAS", vat_number="44732829320", country_code="FR",
              address=Address("1 rue de Rivoli", "75001", "Paris", country="FR"), email="achats@example.com",
              phone="+33100000000", contact_name="Service achats", registration_number="732829320")


def _invoice(**changes: object) -> Invoice:
    """Una fattura con tutto quello che il modello sa dire."""
    base: dict = {
        "number": "1/2027", "date": date(2027, 1, 11), "seller": SELLER, "buyer": BUYER,
        "lines": [
            LineItem("Pastiglie freno", Decimal(2), Decimal("80.00"), Decimal(22), "PZ", article_code="SKU-1",
                     article_codes=[ArticleCode("EAN", "4006381333931"), ArticleCode("PRODUTTORE", "X-1"),
                                    ArticleCode("CLIENTE", "C-9"), ArticleCode("TARIC", "87083010")],
                     discounts=percent_discounts("80.00", 2, 50, 10), period_start=date(2027, 1, 1),
                     period_end=date(2027, 1, 31), management_data=[ManagementData("TARGA", "AA000AA")]),
            LineItem("Consulenza", Decimal(3), Decimal("50.00"), Decimal(0), "BANCALE EPAL",
                     nature=VatNature.EXEMPT)],
        "causale": "Fornitura di gennaio", "payment_terms_note": "30/60 giorni", "buyer_reference": "REF-1",
        "payments": [Payment(PaymentMeans.BANK_TRANSFER, None, date(2027, 2, 28), BankAccount(
            IBAN, bank_name="Banca Demo", holder="Ricambi Demo S.r.l.", bic="BPPIITRRXXX"))],
        "references": [DocumentReference("order", "OC-1", date(2027, 1, 2)),
                       DocumentReference("contract", "CTR-1", date(2026, 1, 2)),
                       DocumentReference("ddt", "D-1", date(2027, 1, 3)),
                       DocumentReference("invoice", "99/2026", date(2026, 12, 3))],
        "attachments": [Attachment("listino.pdf", b"%PDF-1.4", "application/pdf", "Listino")],
        "allowances_charges": [AllowanceCharge(Decimal("5.00"), vat_rate=Decimal(22), reason="Fedeltà"),
                               AllowanceCharge(Decimal("3.00"), True, Decimal(22), "Trasporto")],
        "stamp_duty": Decimal("2.00"),
    }
    return Invoice(**{**base, **changes})


def _build(profile: str, invoice: Invoice | None = None) -> ET.Element:
    return ET.fromstring(build_cii_xml(invoice or _invoice(), guideline=FACTURX_PROFILES[profile]))


def _name(el: ET.Element) -> str:
    return el.tag.rpartition("}")[2]


def _has(root: ET.Element, name: str) -> bool:
    return any(_name(el) == name for el in root.iter())


def _refused(root: ET.Element, admitted: dict[str, str]) -> list[str]:
    """Gli elementi che lo schema non ha, o che non stanno in quell'ordine."""
    out = []
    for parent in root.iter():
        allowed = admitted.get(_name(parent), "").split()
        position = 0
        for child in (_name(el) for el in parent):
            if child not in allowed:
                out.append(f"{_name(parent)}/{child}")
            elif allowed.index(child) < position:
                out.append(f"{_name(parent)}/{child} fuori ordine")
            else:
                position = allowed.index(child)
    return out


@pytest.mark.parametrize("profile", ELEMENTS)
@pytest.mark.parametrize("document", ["fattura", "nota di credito", "cedente francese", "essenziale"])
def test_a_profile_writes_only_what_its_schema_has(profile, document):
    invoice = {
        "fattura": _invoice,
        "nota di credito": lambda: credit_note_for(_invoice(), number="NC-1", date=date(2027, 1, 12)),
        "cedente francese": lambda: _invoice(seller=BUYER, buyer=BUYER, stamp_duty=None),
        "essenziale": lambda: Invoice(number="2", date=date(2027, 1, 11), seller=SELLER, buyer=BUYER,
                                      lines=[LineItem("Merce", Decimal(1), Decimal(10), Decimal(22))]),
    }[document]()
    assert _refused(_build(profile, invoice), ELEMENTS[profile]) == []


def test_the_reader_of_the_lists_sees_what_is_out_of_place():
    """Una prova che non trova mai niente non è una prova: qui l'errore c'è."""
    full = _build("en16931")
    assert "SellerTradeParty/DefinedTradeContact" in _refused(full, ELEMENTS["basic"])
    assert "ApplicableHeaderTradeAgreement/AdditionalReferencedDocument" in _refused(full, ELEMENTS["basic"])
    party = full.find(".//ram:SellerTradeParty", NS)
    party[:] = reversed(party)
    assert any("fuori ordine" in row for row in _refused(full, ELEMENTS["en16931"]))


@pytest.mark.parametrize("profile", ["en16931", "extended", "xrechnung"])
def test_the_full_profiles_keep_everything(profile):
    root = _build(profile)
    for name in ("DefinedTradeContact", "AdditionalReferencedDocument", "AccountName", "BICID",
                 "SellerAssignedID", "ApplicableProductCharacteristic", "CalculationPercent"):
        assert _has(root, name), name


def test_basic_keeps_the_lines_and_loses_the_details():
    root = _build("basic")
    assert len(root.findall(".//ram:IncludedSupplyChainTradeLineItem", NS)) == 2
    assert _has(root, "GlobalID") and _has(root, "IBANID") and _has(root, "DespatchAdviceReferencedDocument")
    for name in ("DefinedTradeContact", "AdditionalReferencedDocument", "AccountName", "BICID",
                 "SellerAssignedID", "ApplicableProductCharacteristic", "CalculationPercent"):
        assert not _has(root, name), name
    # L'indirizzo elettronico (BT-34, BT-49) resta: è a lui che il file viene consegnato.
    assert len(root.findall(".//ram:URIUniversalCommunication", NS)) == 2


def test_minimum_says_who_how_much_and_nothing_else():
    root = _build("minimum")
    buyer = root.find(".//ram:BuyerTradeParty", NS)
    assert [_name(el) for el in buyer] == ["Name", "SpecifiedLegalOrganization"]
    assert [_name(el) for el in root.find(".//ram:SellerTradeParty", NS)] == [
        "Name", "SpecifiedLegalOrganization", "PostalTradeAddress", "SpecifiedTaxRegistration",
        "SpecifiedTaxRegistration"]
    assert not list(root.find(".//ram:ApplicableHeaderTradeDelivery", NS))


@pytest.mark.parametrize("profile", ELEMENTS)
def test_every_profile_asks_for_the_same_money(profile):
    invoice = _invoice()
    root = _build(profile, invoice)
    total = root.find(".//ram:SpecifiedTradeSettlementHeaderMonetarySummation", NS)
    assert Decimal(total.findtext("ram:DuePayableAmount", namespaces=NS)) == invoice.total_document()
    assert Decimal(total.findtext("ram:TaxTotalAmount", namespaces=NS)) == invoice.tax_total()


@pytest.mark.parametrize("profile", ["basic", "basicwl"])
def test_a_rounding_with_no_place_for_it_is_refused_with_the_way_out(profile):
    """Senza ``RoundingAmount`` il dovuto non è più la somma delle altre cifre (BR-CO-16)."""
    with pytest.raises(RenderError, match=r"arrotondamento \(0\.01 EUR\).*en16931"):
        _build(profile, _invoice(rounding=Decimal("0.01")))
    _build(profile, _invoice(rounding=Decimal("0.00")))


def test_a_rounding_goes_where_it_has_a_place():
    assert _has(_build("en16931", _invoice(rounding=Decimal("0.01"))), "RoundingAmount")
    minimum = _build("minimum", _invoice(rounding=Decimal("0.01")))
    assert _refused(minimum, ELEMENTS["minimum"]) == []


def test_the_bank_goes_out_with_its_bic_and_without_its_name():
    """EN 16931 ha il BIC (BT-86) e non il nome: lo schema respingeva il file."""
    institution = _build("en16931").find(".//ram:PayeeSpecifiedCreditorFinancialInstitution", NS)
    assert [(_name(el), el.text) for el in institution] == [("BICID", "BPPIITRRXXX")]
    nameless = Payment(PaymentMeans.BANK_TRANSFER, None, None, BankAccount(IBAN, bank_name="Banca Demo"))
    assert not _has(_build("en16931", _invoice(payments=[nameless])), "PayeeSpecifiedCreditorFinancialInstitution")


def test_a_bank_name_in_a_received_file_is_still_read():
    xml = build_cii_xml(_invoice()).replace(
        b"<ram:BICID>BPPIITRRXXX</ram:BICID>", b"<ram:BICID>BPPIITRRXXX</ram:BICID><ram:Name>Banca Demo</ram:Name>")
    assert parse_invoice(xml).payments[0].account.bank_name == "Banca Demo"


def test_a_document_has_one_means_of_payment():
    """BT-81 è uno solo (CII-SR-467): quello del primo pagamento, come in UBL."""
    plan = [Payment(PaymentMeans.RIBA, Decimal("50"), date(2027, 2, 28)),
            Payment(PaymentMeans.RIBA, Decimal("50"), date(2027, 3, 31)),
            Payment(PaymentMeans.CASH, Decimal("50"))]
    root = _build("en16931", _invoice(payments=plan))
    codes = [el.text for el in root.findall(".//ram:SpecifiedTradeSettlementPaymentMeans/ram:TypeCode", NS)]
    assert codes == [PaymentMeans.RIBA.uncl4461] * 2
    ubl = parse_invoice(build_ubl_xml(_invoice(payments=plan)))
    assert [p.means.uncl4461 for p in ubl.payments] == codes[:1]


@pytest.mark.parametrize("profile", ELEMENTS)
def test_every_profile_can_be_read_back(profile):
    invoice = _invoice()
    xml = build_cii_xml(invoice, guideline=FACTURX_PROFILES[profile])
    back = parse_invoice(xml)
    assert (back.number, back.date, back.currency) == (invoice.number, invoice.date, "EUR")
    assert (back.seller.name, back.seller.country_code) == (SELLER.name, "IT")
    assert back.buyer.name == BUYER.name
    declared = compare_declared_totals(xml)
    assert invoice.total_document() in declared.values()


def test_the_country_minimum_does_not_say_is_the_sellers():
    """MINIMUM non ha l'indirizzo del cessionario: per un cedente francese è la Francia, non l'Italia."""
    xml = build_cii_xml(_invoice(seller=BUYER, stamp_duty=None), guideline=FACTURX_PROFILES["minimum"])
    assert parse_invoice(xml).buyer.country_code == "FR"


# ── Il codice fiscale del cliente ──────────────────────────────────────────

PRIVATE = Party(first_name="Maria", last_name="Bianchi", tax_code="BNCMRA80A41F205K",
                address=Address("Via Prova 3", "20121", "Milano", "MI"))


def _buyer(root: ET.Element) -> ET.Element:
    return next(el for el in root.iter() if _name(el) == "BuyerTradeParty")


@pytest.mark.parametrize("profile", FACTURX_PROFILES)
def test_the_tax_registration_of_a_buyer_is_its_vat_number_or_nothing(profile):
    # In EN 16931 la registrazione fiscale «FC» è del solo cedente (BT-32): scritta sul
    # cliente, le regole ufficiali respingono il file in tutti i profili.
    buyer = _buyer(_build(profile, _invoice(buyer=PRIVATE)))
    assert not buyer.findall("ram:SpecifiedTaxRegistration", NS)
    codes = [(i.get("schemeID"), i.text) for i in buyer.findall("ram:GlobalID", NS)]
    assert codes == ([] if profile == "minimum" else [("0210", PRIVATE.tax_code)])


def test_the_tax_registrations_of_the_seller_are_both_there():
    seller = next(el for el in _build("en16931").iter() if _name(el) == "SellerTradeParty")
    assert [(i.get("schemeID"), i.text) for i in seller.findall("ram:SpecifiedTaxRegistration/ram:ID", NS)] == [
        ("VA", "IT07643520567"), ("FC", "07643520567")]


@pytest.mark.parametrize("profile", ["basicwl", "basic", "en16931", "extended", "xrechnung"])
def test_a_private_customer_is_read_back(profile):
    back = parse_invoice(build_cii_xml(_invoice(buyer=PRIVATE), guideline=FACTURX_PROFILES[profile]))
    assert (back.buyer.tax_code, back.buyer.vat_number) == (PRIVATE.tax_code, None)


def test_a_foreign_tax_code_is_an_identifier_and_a_customer_number_is_not_a_tax_code():
    # Fuori dall'Italia il codice fiscale non ha uno schema: esce come identificativo del
    # cliente, che nei file altrui è il numero di cliente e perciò non si rilegge.
    german = Party(first_name="Max", last_name="Muster", tax_code="12345678903", country_code="DE",
                   address=Address("Hauptstrasse 1", "10115", "Berlin", country="DE"))
    shop = Party(name="Teile Demo GmbH", vat_number="136695976", country_code="DE", address=german.address)
    xml = build_cii_xml(Invoice(number="1", date=date(2027, 1, 11), seller=shop, buyer=german,
                                lines=[LineItem("Bremsbeläge", Decimal(1), Decimal(80), Decimal(19))]))
    buyer = _buyer(ET.fromstring(xml))
    assert [_name(el) for el in buyer][:2] == ["ID", "Name"]
    assert (buyer.findtext("ram:ID", None, NS), buyer.find("ram:SpecifiedTaxRegistration", NS)) == ("12345678903", None)
    assert parse_invoice(xml).buyer.tax_code is None
