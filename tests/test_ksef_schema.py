"""Ogni FA(3) che il pacchetto scrive deve passare lo schema ufficiale.

KSeF rifiuta un file non conforme con lo stato 430 («Błąd weryfikacji pliku
faktury»): lo schema è il primo giudice, e l'unico che non condivide gli
errori del renderer e del lettore (vedi tests/schemas/ksef/README.md).

La matrice parte dai campi del modello e dai rami del renderer, uno alla
volta: tipo di documento, aliquote e codici, parti, pagamenti, riferimenti,
valuta. Niente ``importorskip``: lxml è fra le dipendenze di sviluppo.
"""
from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

from einvoice import (
    Address,
    AllowanceCharge,
    BankAccount,
    DocumentReference,
    DocumentType,
    Invoice,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    VatNature,
    WithholdingTax,
    get_renderer,
    renderer_for_country,
)
from einvoice.errors import RenderError
from einvoice.formats.ksef import KsefDetails, KsefRenderer, build_ksef_xml, ksef_rate_code

SCHEMAS = Path(__file__).parent / "schemas" / "ksef"
NS = {"f": "http://crd.gov.pl/wzor/2025/06/25/13775/"}
CREATED = datetime(2026, 12, 8, 9, 30, tzinfo=UTC)


class _Local(etree.Resolver):
    """Gli import di crd.gov.pl verso le copie vendorizzate: nessuna rete."""

    def resolve(self, url, pubid, context):
        local = SCHEMAS / url.rsplit("/", 1)[-1]
        return self.resolve_filename(str(local), context) if local.exists() else None


def _schema(name: str) -> etree.XMLSchema:
    parser = etree.XMLParser(no_network=True, load_dtd=False, resolve_entities=False)
    parser.resolvers.add(_Local())
    return etree.XMLSchema(etree.parse(str(SCHEMAS / name), parser))


FA3 = _schema("schemat_FA(3)_v1-0E.xsd")
UPO = _schema("upo-v4-3.xsd")


def assert_valid(xml: bytes, schema: etree.XMLSchema = FA3) -> etree._Element:
    doc = etree.fromstring(xml)
    if not schema.validate(doc):
        errors = "\n".join(f"  riga {e.line}: {e.message}" for e in schema.error_log)
        pytest.fail(f"FA(3) non conforme allo schema ufficiale:\n{errors}")
    return doc


def seller() -> Party:
    return Party(name="Restauracja Pod Lipą sp. z o.o.", vat_number="5260001246",
                 country_code="PL", email="biuro@podlipa.pl", phone="+48221234567",
                 registration_number="0000012345",
                 address=Address("ul. Marszałkowska 1", "00-001", "Warszawa", country="PL"))


def buyer() -> Party:
    return Party(name="Firma Klient S.A.", vat_number="7680002466", country_code="PL",
                 address=Address("ul. Długa 5", "30-001", "Kraków", country="PL"))


def invoice(**changes) -> Invoice:
    base = Invoice(
        number="FV/2026/12/001", date=date(2026, 12, 8), seller=seller(), buyer=buyer(),
        lines=[LineItem("Obiad firmowy", 10, Decimal("45.00"), 8, unit_of_measure="szt."),
               LineItem("Wino", 2, Decimal("80.00"), 23)],
        currency="PLN",
    )
    return dataclasses.replace(base, **changes)


def render(inv: Invoice, **details) -> bytes:
    return build_ksef_xml(inv, details=KsefDetails(created_at=CREATED, **details))


def text(doc: etree._Element, path: str) -> str | None:
    return doc.findtext(path, namespaces=NS)


# ── la matrice: un ramo alla volta, ognuno valido ──────────────────────────


def _credit_note() -> Invoice:
    return invoice(number="FK/2026/12/001", document_type=DocumentType.CREDIT_NOTE,
                   lines=[LineItem("Wino", 1, Decimal("80.00"), 23)],
                   references=[DocumentReference("invoice", "FV/2026/12/001", date(2026, 12, 8))])


CASES = {
    "vendita ordinaria": (lambda: invoice(), {}),
    "consumatore senza NIP": (lambda: invoice(buyer=Party(
        name="Anna Nowak", country_code="PL",
        address=Address("ul. Biała 52a", "11-111", "Poznań", country="PL"))), {}),
    "acquirente UE con partita IVA": (lambda: invoice(
        buyer=Party(name="EFG GmbH", vat_number="DE136695976", country_code="DE",
                    address=Address("Blümchenstraße 1", "10999", "Berlin", country="DE")),
        lines=[LineItem("Lodówka", 1, Decimal("4000"), 0, nature=VatNature.NOT_TAXABLE)]), {}),
    "acquirente greco (prefisso EL)": (lambda: invoice(
        buyer=Party(name="Alfa AE", vat_number="094014201", country_code="GR",
                    address=Address("Odos 1", "10431", "Athina", country="GR")),
        lines=[LineItem("Usługa", 1, Decimal("100"), 0, nature=VatNature.NOT_SUBJECT_ART7)]),
        {"rate_codes": {1: "np II"}}),
    "esportazione extra UE": (lambda: invoice(
        buyer=Party(name="ACME Inc.", vat_number="12-3456789", country_code="US",
                    address=Address("1 Main St", "10001", "New York", country="US")),
        lines=[LineItem("Pralka", 2, Decimal("900"), 0, nature=VatNature.NOT_TAXABLE_EXPORT)]), {}),
    "esente con base giuridica": (lambda: invoice(lines=[
        LineItem("Karnet na siłownię dla ucznia", 1, Decimal("120"), 0, nature=VatNature.EXEMPT,
                 exemption_reason="art. 43 ust. 1 pkt 32 ustawy o VAT"),
        LineItem("Napój", 1, Decimal("10"), 23)]), {}),
    "inversione contabile interna": (lambda: invoice(lines=[
        LineItem("Złom", 100, Decimal("2.5"), 0, nature=VatNature.REVERSE_CHARGE_OTHER)]), {}),
    "aliquota zero nazionale e 5%": (lambda: invoice(lines=[
        LineItem("Książka", 1, Decimal("40"), 5), LineItem("Usługa 0%", 1, Decimal("10"), 0)]), {}),
    "fuori campo np I": (lambda: invoice(lines=[
        LineItem("Montaż za granicą", 1, Decimal("500"), 0, nature=VatNature.NOT_SUBJECT)]),
        {"rate_codes": {1: "np I"}}),
    "sconti di riga e di documento": (lambda: invoice(
        lines=[LineItem("Wino", 2, Decimal("80"), 23, discounts=[AllowanceCharge(Decimal("10"))]),
               LineItem("Obiad", 3, Decimal("45"), 8, discounts=[AllowanceCharge(Decimal("10"))])],
        allowances_charges=[AllowanceCharge(Decimal("5"), vat_rate=Decimal("23"), reason="Rabat"),
                            AllowanceCharge(Decimal("3"), is_charge=True, vat_rate=Decimal("8"))]),
        {}),
    "periodo di fatturazione": (lambda: invoice(lines=[
        LineItem("Karnet miesięczny", 1, Decimal("150"), 8, period_start=date(2026, 11, 1),
                 period_end=date(2026, 11, 30))]), {}),
    "data di consegna unica": (lambda: invoice(lines=[
        LineItem("Obiad", 1, Decimal("45"), 8, period_start=date(2026, 12, 7),
                 period_end=date(2026, 12, 7))]), {}),
    "date di consegna per riga": (lambda: invoice(lines=[
        LineItem("Obiad", 1, Decimal("45"), 8, period_start=date(2026, 12, 6),
                 period_end=date(2026, 12, 6)),
        LineItem("Kolacja", 1, Decimal("60"), 8, period_start=date(2026, 12, 7),
                 period_end=date(2026, 12, 7))]), {}),
    "pagamento con bonifico, conto e scadenze": (lambda: invoice(payments=[
        Payment(PaymentMeans.BANK_TRANSFER, due_date=date(2026, 12, 22),
                account=BankAccount("PL61 1090 1014 0000 0712 1981 2874", bic="WBKPPLPP",
                                    bank_name="Santander Bank Polska")),
        Payment(PaymentMeans.BANK_TRANSFER, due_date=date(2027, 1, 22),
                account=BankAccount("PL61109010140000071219812874"))]), {}),
    "pagamento con carta": (lambda: invoice(payments=[Payment(PaymentMeans.CARD)]), {}),
    "pagamento senza equivalente (SEPA)": (lambda: invoice(
        payments=[Payment(PaymentMeans.SEPA_DD, due_date=date(2026, 12, 30))]), {}),
    "riferimenti: ordine, contratto, WZ": (lambda: invoice(references=[
        DocumentReference("order", "ZAM/1", date(2026, 12, 1)),
        DocumentReference("contract", "UM/7"), DocumentReference("ddt", "WZ/2026/55")]), {}),
    "causale e condizioni lunghe": (lambda: invoice(
        causale="Kolacja świąteczna " * 30, payment_terms_note="Płatne przelewem w 14 dni."), {}),
    "pagamento diviso (MPP)": (lambda: invoice(split_payment=True), {}),
    "metodo di cassa, autofattura, sistema": (lambda: invoice(), {
        "cash_accounting": True, "self_billing": True, "system_info": "einvoice"}),
    "valuta estera con cambio": (lambda: invoice(currency="EUR"),
                                 {"exchange_rate": Decimal("4.2512")}),
    "nota di credito (KOR)": (_credit_note, {
        "ksef_numbers": {"FV/2026/12/001": "5265877635-20250826-0100001AF629-AF"},
        "correction_reason": "zwrot towaru", "correction_type": 2}),
    "nota di credito su fattura fuori KSeF": (_credit_note, {}),
    "nota di debito (KOR positiva)": (lambda: dataclasses.replace(
        _credit_note(), document_type=DocumentType.DEBIT_NOTE), {}),
    "acconto (ZAL) con l'ordine": (lambda: invoice(
        number="FZ/2026/1", document_type=DocumentType.ADVANCE,
        lines=[LineItem("Zaliczka na zamówienie ZAM/1", 1, Decimal("1000"), 23)]),
        {"order_lines": [LineItem("Catering weselny", 1, Decimal("30000"), 8),
                         LineItem("Alkohol", 1, Decimal("5000"), 23)]}),
    "fattura semplificata (UPR)": (lambda: invoice(
        document_type=DocumentType.SIMPLIFIED_INVOICE,
        buyer=Party(vat_number="7680002466", country_code="PL"),
        lines=[LineItem("Obiad", 2, Decimal("45"), 8)]), {}),
    "nota di credito semplificata (KOR)": (lambda: invoice(
        document_type=DocumentType.SIMPLIFIED_CREDIT_NOTE,
        lines=[LineItem("Obiad", 1, Decimal("45"), 8)],
        references=[DocumentReference("invoice", "FV/1", date(2026, 12, 1))]), {}),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_every_branch_of_the_renderer_passes_the_official_schema(case):
    build, details = CASES[case]
    assert_valid(render(build(), **details))


# ── cosa dicono i campi ────────────────────────────────────────────────────


def test_totals_per_rate_go_where_the_schema_says():
    """23 → P_13_1/P_14_1, 8 → P_13_2/P_14_2; P_15 è il totale del documento."""
    inv = invoice()
    doc = assert_valid(render(inv))
    assert text(doc, "f:Fa/f:P_13_1") == "160.00" and text(doc, "f:Fa/f:P_14_1") == "36.80"
    assert text(doc, "f:Fa/f:P_13_2") == "450.00" and text(doc, "f:Fa/f:P_14_2") == "36.00"
    assert Decimal(text(doc, "f:Fa/f:P_15")) == inv.total_document() == Decimal("682.80")
    assert [e.text for e in doc.iterfind("f:Fa/f:FaWiersz/f:P_12", NS)] == ["8", "23"]


def test_a_credit_note_carries_the_difference_with_its_minus_sign():
    """FA(3) scrive la correzione come differenza: una riduzione è negativa,
    mentre il modello tiene gli importi della nota di credito positivi."""
    note = _credit_note()
    assert note.total_document() > 0
    doc = assert_valid(render(note))
    assert text(doc, "f:Fa/f:RodzajFaktury") == "KOR"
    assert text(doc, "f:Fa/f:P_13_1") == "-80.00" and text(doc, "f:Fa/f:P_14_1") == "-18.40"
    assert text(doc, "f:Fa/f:P_15") == "-98.40"
    assert text(doc, "f:Fa/f:FaWiersz/f:P_8B") == "1"
    assert text(doc, "f:Fa/f:FaWiersz/f:P_11") == "-80.00"


def test_a_debit_note_is_a_positive_correction():
    doc = assert_valid(render(dataclasses.replace(_credit_note(),
                                                  document_type=DocumentType.DEBIT_NOTE)))
    assert text(doc, "f:Fa/f:RodzajFaktury") == "KOR"
    assert text(doc, "f:Fa/f:P_15") == "98.40"


def test_the_corrected_invoice_is_named_with_its_ksef_number_or_marked_outside_ksef():
    number = "5265877635-20250826-0100001AF629-AF"
    doc = assert_valid(render(_credit_note(), ksef_numbers={"FV/2026/12/001": number},
                              correction_reason="zwrot", correction_type=1))
    block = "f:Fa/f:DaneFaKorygowanej"
    assert text(doc, f"{block}/f:NrFaKorygowanej") == "FV/2026/12/001"
    assert text(doc, f"{block}/f:DataWystFaKorygowanej") == "2026-12-08"
    assert text(doc, f"{block}/f:NrKSeF") == "1" and text(doc, f"{block}/f:NrKSeFFaKorygowanej") == number
    assert text(doc, "f:Fa/f:PrzyczynaKorekty") == "zwrot" and text(doc, "f:Fa/f:TypKorekty") == "1"

    outside = assert_valid(render(_credit_note()))
    assert text(outside, f"{block}/f:NrKSeFN") == "1"
    assert text(outside, f"{block}/f:NrKSeFFaKorygowanej") is None


def test_line_discount_is_per_unit_like_the_ministrys_own_example():
    """Esempio 4 del Ministero: 20 × (1000 − 100) = 18000. P_10 è per unità."""
    inv = invoice(lines=[LineItem("Pralka", 20, Decimal("1000"), 23,
                                  discounts=[AllowanceCharge(Decimal("2000"))])])
    doc = assert_valid(render(inv))
    assert text(doc, "f:Fa/f:FaWiersz/f:P_9A") == "1000.00"
    assert text(doc, "f:Fa/f:FaWiersz/f:P_10") == "100.00"
    assert text(doc, "f:Fa/f:FaWiersz/f:P_11") == "18000.00"


def test_a_discount_that_does_not_divide_goes_into_the_net_price():
    inv = invoice(lines=[LineItem("Wino", 3, Decimal("80"), 23,
                                  discounts=[AllowanceCharge(Decimal("10"))])])
    doc = assert_valid(render(inv))
    assert text(doc, "f:Fa/f:FaWiersz/f:P_10") is None
    assert text(doc, "f:Fa/f:FaWiersz/f:P_9A") == "76.666667"
    assert text(doc, "f:Fa/f:FaWiersz/f:P_11") == "230.00"


def test_foreign_currency_states_the_vat_in_zloty_too():
    """Art. 106e ust. 11: l'IVA anche in PLN (P_14_xW), col cambio sulle righe."""
    doc = assert_valid(render(invoice(currency="EUR"), exchange_rate=Decimal("4.5005")))
    assert text(doc, "f:Fa/f:KodWaluty") == "EUR"
    assert text(doc, "f:Fa/f:P_14_1W") == f"{Decimal('36.80') * Decimal('4.5005'):.2f}"
    assert {e.text for e in doc.iterfind("f:Fa/f:FaWiersz/f:KursWaluty", NS)} == {"4.5005"}


def test_exempt_lines_carry_their_legal_basis_and_the_flag():
    inv = CASES["esente con base giuridica"][0]()
    doc = assert_valid(render(inv))
    assert text(doc, "f:Fa/f:Adnotacje/f:Zwolnienie/f:P_19") == "1"
    assert text(doc, "f:Fa/f:Adnotacje/f:Zwolnienie/f:P_19A") == "art. 43 ust. 1 pkt 32 ustawy o VAT"
    assert text(doc, "f:Fa/f:P_13_7") == "120.00"


@pytest.mark.parametrize(("case", "reverse"), [
    ("inversione contabile interna", "1"), ("acquirente greco (prefisso EL)", "1"),
    ("vendita ordinaria", "2"), ("acquirente UE con partita IVA", "2"),
])
def test_reverse_charge_annotation_follows_who_settles_the_vat(case, reverse):
    build, details = CASES[case]
    assert text(assert_valid(render(build(), **details)), "f:Fa/f:Adnotacje/f:P_18") == reverse


def test_eu_buyer_is_identified_by_vat_ue_and_greece_by_el():
    doc = assert_valid(render(*[CASES["acquirente greco (prefisso EL)"][0]()],
                              rate_codes={1: "np II"}))
    assert text(doc, "f:Podmiot2/f:DaneIdentyfikacyjne/f:KodUE") == "EL"
    assert text(doc, "f:Podmiot2/f:DaneIdentyfikacyjne/f:NrVatUE") == "094014201"
    assert text(doc, "f:Podmiot1/f:PrefiksPodatnika") == "PL"
    assert text(doc, "f:Fa/f:P_13_9") == "100.00"


def test_a_consumer_is_written_without_an_identifier():
    doc = assert_valid(render(CASES["consumatore senza NIP"][0]()))
    assert text(doc, "f:Podmiot2/f:DaneIdentyfikacyjne/f:BrakID") == "1"


def test_split_payment_flag_becomes_p18a():
    assert text(assert_valid(render(invoice(split_payment=True))),
                "f:Fa/f:Adnotacje/f:P_18A") == "1"
    assert text(assert_valid(render(invoice())), "f:Fa/f:Adnotacje/f:P_18A") == "2"


def test_an_advance_invoice_carries_the_order_it_is_paid_against():
    build, details = CASES["acconto (ZAL) con l'ordine"]
    doc = assert_valid(render(build(), **details))
    assert text(doc, "f:Fa/f:RodzajFaktury") == "ZAL"
    # 30000 + 8% + 5000 + 23% = 32400 + 6150
    assert text(doc, "f:Fa/f:Zamowienie/f:WartoscZamowienia") == "38550.00"
    assert [e.text for e in doc.iterfind("f:Fa/f:Zamowienie/f:ZamowienieWiersz/f:P_12Z", NS)] == ["8", "23"]


def test_renderer_for_poland_is_fa3_and_the_registry_knows_it():
    assert isinstance(renderer_for_country("PL"), KsefRenderer)
    assert isinstance(get_renderer("ksef"), KsefRenderer)
    rendered = KsefRenderer(details=KsefDetails(created_at=CREATED)).render(invoice())
    assert rendered.standard == "ksef" and rendered.filename.endswith(".xml")
    assert_valid(rendered.content)


def test_the_same_details_render_the_same_bytes():
    """L'hash del file è ciò su cui KSeF riconosce i duplicati e KOD I verifica."""
    assert render(invoice()) == render(invoice())


# ── ciò che il renderer rifiuta invece di inventare ───────────────────────


@pytest.mark.parametrize(("change", "details", "fragment"), [
    ({"seller": Party(name="X", vat_number="DE136695976", country_code="DE",
                      address=Address("A", "1", "B", country="DE"))}, {}, "NIP polacco"),
    ({"currency": "EUR"}, {}, "exchange_rate"),
    ({"lines": [LineItem("Taxi", 1, Decimal("10"), 4)]}, {}, "taxi"),
    ({"lines": [LineItem("Usługa", 1, Decimal("10"), 0, nature=VatNature.NOT_SUBJECT_ART7)]},
     {}, "rate_codes"),
    ({"lines": [LineItem("Towar używany", 1, Decimal("10"), 0, nature=VatNature.MARGIN)]},
     {}, "rate_codes"),
    ({"lines": [LineItem("Szkolenie", 1, Decimal("10"), 0, nature=VatNature.EXEMPT)]},
     {}, "base giuridica"),
    ({"withholdings": [WithholdingTax(Decimal("1"), Decimal("20"))]}, {}, "ritenuta"),
    ({"rounding": Decimal("0.01")}, {}, "arrotondamento"),
    ({"document_type": DocumentType.CREDIT_NOTE}, {}, "KOR"),
    ({"document_type": DocumentType.CREDIT_NOTE,
      "references": [DocumentReference("invoice", "FV/1")]}, {}, "data della fattura"),
    ({"document_type": DocumentType.ADVANCE}, {}, "order_lines"),
    ({"document_type": DocumentType.SELF_INVOICE_FOREIGN_SERVICES}, {}, "documento italiano"),
    ({"document_type": DocumentType.SIMPLIFIED_INVOICE}, {}, "450"),
    ({"payments": [Payment(PaymentMeans.CASH), Payment(PaymentMeans.CARD)]}, {}, "una sola forma"),
    ({}, {"rate_codes": {1: "23"}}, "non corrisponde"),
    ({}, {"rate_codes": {1: "np X"}}, "sconosciuto"),
    ({"lines": [LineItem("x" * 513, 1, Decimal("1"), 23)]}, {}, "512"),
])
def test_what_fa3_cannot_say_is_refused_with_the_reason(change, details, fragment):
    with pytest.raises(RenderError) as exc:
        render(invoice(**change), **details)
    assert fragment in str(exc.value)


def test_rate_code_derivation_is_only_where_the_model_is_unambiguous():
    def code(rate, nature=None):
        return ksef_rate_code(LineItem("x", 1, Decimal("1"), rate, nature=nature))

    assert code(23) == "23" and code(8) == "8" and code(5) == "5" and code(0) == "0 KR"
    assert code(0, VatNature.NOT_TAXABLE) == "0 WDT"
    assert code(0, VatNature.NOT_TAXABLE_EXPORT) == "0 EX"
    assert code(0, VatNature.EXEMPT) == "zw"
    assert code(0, VatNature.REVERSE_CHARGE_CONSTRUCTION) == "oo"
    for ambiguous in (VatNature.NOT_SUBJECT, VatNature.NOT_SUBJECT_ART7, VatNature.EXCLUDED,
                      VatNature.VAT_PAID_OTHER_EU, VatNature.NOT_TAXABLE_SAN_MARINO):
        with pytest.raises(RenderError):
            code(0, ambiguous)
