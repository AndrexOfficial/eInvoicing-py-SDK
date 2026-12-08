"""La Polonia nel resto del pacchetto: profilo, catalogo dei formati, rilievi."""
from __future__ import annotations

from decimal import Decimal

from einvoice import LineItem, country_reference, profile_for, renderer_for_country
from einvoice.formats.catalog import renderer_spec, renderers_for_country
from einvoice.formats.ksef import KsefRenderer
from test_ksef_schema import invoice


def test_poland_is_covered_and_says_by_what():
    profile = profile_for("PL")
    assert profile.default_standard == "ksef"
    assert profile.regime.network == "ksef" and profile.regime.covered_by_this_package
    assert "2026-02-01" in profile.regime.notes and "2026-04-01" in profile.regime.notes
    assert isinstance(renderer_for_country("PL"), KsefRenderer)
    # Il profilo resta quello polacco in tutto il resto.
    assert profile.tax_id_label == "NIP" and profile.currency_hint == "PLN"
    assert profile.validate_tax_id("5260001246")


def test_the_format_catalog_offers_fa3_first_to_a_polish_seller_and_to_nobody_else():
    assert [s.key for s in renderers_for_country("PL")][0] == "ksef"
    assert "ksef" not in [s.key for s in renderers_for_country("DE")]
    assert renderer_spec("ksef").syntax == "KSeF FA(3) 1-0E"
    assert country_reference("PL")


def test_above_15000_pln_the_split_payment_question_is_asked_not_imposed():
    big = invoice(lines=[LineItem("Catering", 1, Decimal("15000"), 8)])
    codes = [a.code for a in big.check()]
    assert "pl_split_payment" in codes
    big.split_payment = True
    assert "pl_split_payment" not in [a.code for a in big.check()]
    # Sotto la soglia, e in un'altra valuta, nessuna domanda.
    assert "pl_split_payment" not in [a.code for a in invoice().check()]
    euro = invoice(currency="EUR", lines=[LineItem("Catering", 1, Decimal("15000"), 8)])
    assert "pl_split_payment" not in [a.code for a in euro.check()]
    # E non blocca: la fattura resta valida.
    big.split_payment = False
    big.validate()
