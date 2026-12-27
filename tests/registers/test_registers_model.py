"""Le vendite, le impostazioni e i segni: ciò che si rifiuta subito, e ciò che si salva in JSON."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from register_tools import dinner

from einvoice import ValidationError
from einvoice.registers import (
    Maker,
    Mark,
    Operation,
    OriginalReceipt,
    Outcome,
    OutcomeState,
    Paper,
    Problem,
    RegisterDepartment,
    RegisterSettings,
    RegisterStatus,
    SaleLine,
    SimulatedRegister,
    Tender,
    factory_settings,
    family_of,
)
from einvoice.registers.outcome import Verdict
from einvoice.registers.problems import _SENTENCES
from einvoice.registers.text import printable


def _json(value):
    return json.loads(json.dumps(value.to_dict()))


# ── vendite ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("change", "words"), [
    ({"lines": []}, "manca almeno una riga"), ({"tenders": []}, "manca il pagamento"),
    ({"discount": "24.40"}, "deve lasciare qualcosa"), ({"discount": "-1"}, "deve lasciare qualcosa"),
    ({"tenders": [Tender("card", "10.00")]}, "non copre il totale"),
    ({"tenders": [Tender("card", "30.00")]}, "solo i contanti"),
    ({"tenders": [Tender("meal_voucher", "24.00", 3), Tender("card", "1.00")]}, "solo i contanti"),
    ({"lottery_code": "ABCD1234", "customer_tax_id": "RSSMRA80A01H501U"}, "uno solo dei due"),
])
def test_a_sale_that_does_not_add_up_is_refused(change, words):
    with pytest.raises(ValidationError, match=words):
        dinner(**change)


@pytest.mark.parametrize(("change", "words"), [
    ({"amount": "0"}, "maggiore di zero"), ({"amount": "-1"}, "maggiore di zero"),
    ({"amount": "1.005"}, "conta i centesimi"), ({"quantity": "0"}, "maggiore di zero"),
    ({"discount": "11"}, "fra zero e l'importo"), ({"discount": "0.001"}, "conta i centesimi")])
def test_a_line_that_a_register_cannot_ring_up(change, words):
    with pytest.raises(ValidationError, match=words):
        SaleLine(**{"description": "Pane", "amount": "10", **change})


def test_tenders_are_checked():
    for wrong in ({"amount": "0"}, {"amount": "1.999"}, {"amount": "8", "count": 0}, {"amount": "8", "count": 100}):
        with pytest.raises(ValidationError):
            Tender("meal_voucher", **wrong)
    with pytest.raises(ValidationError):
        Tender("bitcoin", "1.00")


def test_cash_comes_last_and_gives_the_change():
    sale = dinner(tenders=[Tender("cash", "20.00"), Tender("card", "10.00")])
    assert [one.method.value for one in sale.tenders] == ["card", "cash"]
    assert (sale.total, sale.tendered, sale.change) == (Decimal("24.40"), Decimal("30.00"), Decimal("5.60"))


def test_netted_spreads_every_discount_and_keeps_the_total():
    sale = dinner(discount="3.33", tenders=[Tender("card", "21.07")])
    net = sale.netted()
    assert net.total == sale.total == Decimal("21.07") and not net.discount
    assert not any(line.discount for line in net.lines) and all(line.amount > 0 for line in net.lines)
    assert net.lines[0].description == "2 x 1,20 Caffè"
    assert dinner(lines=[SaleLine.of("Cena", "24.40", vat_rate=10)]).netted().lines[0].description == "Cena"
    free = dinner(lines=[SaleLine.of("Omaggio", "1.00", vat_rate=10, discount="1.00"),
                         SaleLine.of("Cena", "24.40", vat_rate=10)]).netted()
    assert [line.description for line in free.lines] == ["Cena"]
    gift = dinner(lines=[SaleLine.of("Omaggio", "1.00", vat_rate=22, discount="1.00"),
                         SaleLine.of("Cena", "24.40", vat_rate=10)], discount="4.40").netted()
    assert [(line.description, line.amount) for line in gift.lines] == [("Cena", Decimal("20.00"))]


def test_netted_shares_the_discount_as_the_register_does():
    """Prima fra le aliquote, poi fra le righe: riga per riga verrebbe un centesimo in più a una delle due."""
    sale = dinner(lines=[SaleLine.of("Pane", "0.33", vat_rate=4), SaleLine.of("Latte", "0.33", vat_rate=4),
                         SaleLine.of("Vino", "10.34", vat_rate=22), SaleLine.of("Olio", "9.00", vat_rate=4)],
                  tenders=[Tender("card", "18.99")], discount="1.01")
    taken: dict[str, Decimal] = {}
    for line in sale.netted().lines:
        taken[line.taxed_as] = taken.get(line.taxed_as, Decimal(0)) + line.amount
    # 1,01 × 9,66 / 20,00 = 0,487…  →  0,48 al 4%, e il resto all'aliquota più grande.
    assert taken == {"4": Decimal("9.18"), "22": Decimal("9.81")}
    assert sale.netted().total == sale.total == Decimal("18.99")


def test_what_is_taxed_alike_is_shared_together():
    assert [SaleLine.of("Pane", "1", **tax).taxed_as for tax in (
        {"vat_rate": "10.00"}, {"vat_rate": 4}, {"nature": "N2.2"}, {"vat_rate": 0, "nature": "N4"},
        {"vat_rate": 0}, {"vat_rate": 22, "nature": "N4"}, {"department": 7})] == [
        "10", "4", "N2", "N4", "0", "22", "reparto 7"]


def test_a_nature_alone_means_without_vat():
    assert SaleLine.of("Lezione", "5.00", nature="N4").vat_rate == 0
    assert SaleLine.of("Pane", "5.00").vat_rate is None and SaleLine.of("Pane", "5.00", vat_rate=4).vat_rate == 4


def test_the_italian_tax_code_is_cleaned():
    assert dinner(customer_tax_id=" it 0123 4567 897 ").customer_tax_id == "01234567897"
    # Un cognome può cominciare per IT: non è il prefisso di una partita IVA.
    assert dinner(customer_tax_id="ITLMRA80A01H501X").customer_tax_id.startswith("ITLMRA")


def test_quantities_are_written_only_when_they_add_up():
    assert SaleLine.of("Acqua", "1.10", 3).pieces() == (Decimal(3), Decimal("1.10"))
    assert SaleLine.of("Prosciutto", "19.90", "0.333").pieces() is None
    assert SaleLine("Colli", Decimal("10.00"), quantity=Decimal(3)).pieces() is None
    assert SaleLine("Colli", Decimal("10.00"), quantity=Decimal(3)).quantity_text() == "3 x"
    assert SaleLine.of("Acqua", "1.10", 3).quantity_text() == "3 x 1,10"
    assert SaleLine.of("Acqua", "1.10").quantity_text() == ""


# ── scontrini citati e impostazioni ────────────────────────────────────


@pytest.mark.parametrize("written", ["0042-0007", " 42-7 ", "42/7", "0042 0007"])
def test_a_reference_is_read_as_it_is_printed(written):
    original = OriginalReceipt.read(written, date(2027, 1, 11), " 99iec 000001 ")
    assert original.reference == "0042-0007" and original.serial == "99IEC000001"


@pytest.mark.parametrize("written", ["", "42", "0042-0007-1", "0000-0001", "1-0", "a-b", "12345-1"])
def test_a_reference_that_is_not_one(written):
    with pytest.raises(ValidationError, match="quattro cifre"):
        OriginalReceipt.read(written, date(2027, 1, 11))


def test_settings_keep_their_passwords_to_themselves():
    settings = RegisterSettings("epson", serial=" 99iec000001 ", user="admin", password="pw-web",
                                journal_password="pw-giornale", payments={"card": "2/3", "cash": ""},
                                departments=[{"index": 4, "rate": "22"}])
    assert settings.serial == "99IEC000001" and settings.departments[0].rate == Decimal(22)
    written = json.dumps(settings.to_dict())
    assert "pw-" not in written and "pw-" not in repr(settings)
    assert {key.value: value for key, value in settings.payments.items()} == {"card": "2/3"}
    assert RegisterSettings.from_dict(json.loads(json.dumps(settings.to_dict(secrets=True)))) == settings
    for wrong in ({"operator": 0}, {"operator": 13}, {"departments": [RegisterDepartment(0)]}):
        with pytest.raises(ValidationError):
            RegisterSettings(Maker.EPSON, **wrong)
    with pytest.raises(ValidationError):
        RegisterSettings("olivetti")


# ── JSON ───────────────────────────────────────────────────────────────


def test_every_operation_survives_json():
    original = OriginalReceipt(1, 2, date(2027, 1, 11), "99IEC000001", "ABCD1234")
    uncertain = Outcome("sale", OutcomeState.UNKNOWN, Problem.DOCUMENT_OPEN, amount=Decimal("24.40"),
                        mark=Mark(closures=3, number=4, takings=Decimal("10.00")))
    for operation in (Operation.check(), Operation.sell(dinner(discount="1.00", tenders=[Tender("cash", "50")])),
                      Operation.void(original), Operation.void(original, dinner()),
                      Operation.refund(original, dinner()), Operation.cash_in("12.50"), Operation.text(["a", "b"]),
                      Operation.z_report(even_if_empty=True), Operation.transmission(7), Operation.settle(uncertain)):
        assert Operation.from_dict(_json(operation)) == operation
    assert Operation.settle(uncertain).queued


def test_an_operation_needs_what_it_says():
    for wrong in (lambda: Operation.cash_in(0), lambda: Operation.cash_out("-3"), lambda: Operation.text([]),
                  lambda: Operation.settle(Outcome("sale", OutcomeState.DONE)),
                  lambda: Operation.from_dict({"kind": "explode"}), lambda: Operation.from_dict({})):
        with pytest.raises(ValidationError):
            wrong()


def test_the_status_draws_its_own_conclusions():
    status = RegisterStatus(in_service=False, cover_open=True, paper=Paper.OUT, closure_needed=True,
                            training=True, files_rejected=2, files_overdue=1, document_open=True)
    assert status.problems == (Problem.NOT_IN_SERVICE, Problem.COVER_OPEN, Problem.CLOSURE_NEEDED)
    assert set(status.warnings) == {Problem.TRAINING_MODE, Problem.FILES_REJECTED, Problem.FILES_WAITING,
                                    Problem.DOCUMENT_OPEN}
    assert not status.ready and RegisterStatus().ready
    assert RegisterStatus.from_dict(_json(status)) == status


# ── il segno ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("before", "after", "verdict"), [
    # Decidono i totali, anche se il numero si è mosso: uno scontrino annullato lo consuma.
    (Mark(1, 5, Decimal("10")), Mark(1, 6, Decimal("10")), Verdict.NOT_ISSUED),
    (Mark(1, 5, Decimal("10")), Mark(1, 6, Decimal("34.40")), Verdict.ISSUED),
    (Mark(1, 5, Decimal("10")), Mark(1, 6, Decimal("34.38")), Verdict.ISSUED),      # l'arrotondamento
    (Mark(1, 5, Decimal("10")), Mark(1, 6, Decimal("17.00")), Verdict.UNCLEAR),     # la vendita di un altro
    (Mark(1, 5, Decimal("10")), Mark(1, 7, Decimal("58.80")), Verdict.UNCLEAR),
    (Mark(1, 5, Decimal("10")), Mark(2, 1, Decimal("24.40")), Verdict.UNCLEAR),     # chiusa in mezzo
    (Mark(1, 0, Decimal("0")), Mark(2, 0, Decimal("0")), Verdict.UNCLEAR),          # e tornata a zero
    # Senza totali: il numero, e solo con l'importo dell'ultimo documento.
    (Mark(1, 5), Mark(1, 5), Verdict.NOT_ISSUED),
    (Mark(1, 5), Mark(1, 6, last_amount=Decimal("24.40")), Verdict.ISSUED),
    (Mark(1, 5), Mark(1, 6, last_amount=Decimal("9.00")), Verdict.UNCLEAR),
    (Mark(1, 5), Mark(1, 6), Verdict.UNCLEAR), (Mark(1, 5), Mark(1, 7, last_amount=Decimal("24.40")), Verdict.UNCLEAR),
    (Mark(), Mark(), Verdict.UNCLEAR), (Mark(1, None), Mark(1, 6), Verdict.UNCLEAR)])
def test_two_marks_compared(before, after, verdict):
    assert before.compare(after, counter="takings", amount=Decimal("24.40")) is verdict


# ── di chi è ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("serial", "manufacturer", "maker"), [
    ("99MEY012345", "Epson", Maker.EPSON), (" 99iec 000001 ", "Epson", Maker.EPSON),
    ("72MU1000001", "RCH", Maker.RCH), ("96MK3000001", "Custom", Maker.CUSTOM),
    # Un Italretail parla la lingua di Custom, un DTR ne ha una sua.
    ("1BIP3000123", "Italretail", Maker.CUSTOM), ("4CIDN000003", "DTR", None)])
def test_the_serial_number_tells_whose_it_is(serial, manufacturer, maker):
    family = family_of(serial)
    assert (family.manufacturer, family.maker, family.supported) == (manufacturer, maker, maker is not None)


@pytest.mark.parametrize("serial", ["", "POS", "99MEY01234", "99MEY0123456", "99MEYABCDEF", "ZZMEY012345", "990EY012345"])
def test_a_serial_number_it_does_not_know_is_not_guessed(serial):
    assert family_of(serial) is None


def test_the_simulated_registers_carry_a_serial_number_of_their_maker():
    for maker in Maker:
        assert family_of(SimulatedRegister(maker).till.serial).maker is maker


# ── le parole ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("problem", list(Problem), ids=lambda one: one.value)
def test_every_problem_says_what_happened_and_what_to_do(problem):
    for locale in ("it", "it-IT", "en", "de"):
        for sentence in (problem.text(locale), problem.advice(locale)):
            assert sentence == sentence.strip() and sentence.endswith(".") and len(sentence) <= 160
            assert "—" not in sentence and ";" not in sentence
    assert problem.text("en") == problem.text("de") != problem.text("it")
    assert set(_SENTENCES) == set(Problem)


def test_a_printable_text():
    assert printable("Città & «dolci» 🍰", 38, keep="à") == 'Città e "dolci"'
    assert printable("Crème brûlée", 38) == "Creme brulee"
    assert printable("Pane (integrale)/2", 38, without="()/") == printable("Pane  integrale  2", 38)
    assert printable("x" * 90, 38) == "x" * 38 and printable("🍰", 38, fallback="Articolo") == "Articolo"
    # Una riga che dice «totale» si confonde con quella del documento: RCH la rifiuta.
    assert printable("Totale parziale", 38) == "Tot. parziale" and printable("TOTALI", 38) == "TOT."


# ── i reparti, prima di vendere ────────────────────────────────────────


def test_a_missing_department_shows_before_selling() -> None:
    settings = factory_settings("epson")
    assert settings.department_for(22).index == 1
    assert settings.department_for("10.00").index == 2
    assert settings.department_for(0, "N4").index == 13
    assert settings.department_for(0) is None               # senza la natura non se ne sceglie una
    assert settings.department_for("12.3") is None


def test_a_department_that_closes_the_receipt_is_not_used() -> None:
    settings = RegisterSettings(Maker.RCH, departments=[
        RegisterDepartment(1, "Rapida", rate=Decimal(22), closes_receipt=True),
        RegisterDepartment(2, "Banco", rate=Decimal(22))])
    assert settings.department_for(22).index == 2


@pytest.mark.parametrize("maker", list(Maker))
def test_factory_settings_are_what_the_protocol_uses_by_itself(maker: Maker) -> None:
    given = factory_settings(maker)
    assert given.payments
    assert bool(given.departments) == (maker is Maker.EPSON)
    assert RegisterSettings.from_dict(given.to_dict()) == given


def test_a_department_written_with_its_nature_alone_has_no_vat() -> None:
    settings = RegisterSettings(Maker.CUSTOM, departments=[{"index": 5, "nature": "n4"}, {"index": 6, "rate": "0"}])
    exempt, generic = settings.departments
    assert (exempt.rate, exempt.nature, generic.nature) == (Decimal(0), "N4", None)
    assert settings.department_for(0, "N4") is exempt
    assert settings.department_for(0, "N2.2") is generic    # i sottogruppi sono della fattura
    assert RegisterSettings.from_dict(settings.to_dict()) == settings


@pytest.mark.parametrize("wrong", [
    {"index": 0, "rate": "22"}, {"index": 100, "rate": "22"}, {"index": 1, "nature": "N9"},
    {"index": 1, "nature": "esente"}, {"index": 1, "rate": "22", "nature": "N4"}])
def test_a_department_that_cannot_exist_is_refused(wrong) -> None:
    with pytest.raises(ValidationError, match=r"[Rr]eparto"):
        RegisterSettings(Maker.EPSON, departments=[wrong])
