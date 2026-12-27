"""L'elenco dei codici di scarto: completo, coerente, leggibile da chi non ha
le specifiche davanti."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from einvoice import SDI_ERRORS, describe_sdi_error, parse_sdi_receipt, validate_codice_fiscale
from einvoice.sdi_codes import SDI_ERRORS_VERIFIED_AGAINST

#: I codici dell'Appendice 1 delle specifiche tecniche 1.9.1, uno per uno (la
#: 1.9.1, in vigore dal 15 maggio 2026, aggiunge il 00327; la 1.10 non cambia
#: l'elenco).
OFFICIAL = ["00001", "00002", "00003", "00100", "00101", "00102", "00103", "00104", "00105", "00106", "00107", "00200", "00201", "00300", "00301", "00303", "00305", "00306", "00311", "00312", "00313", "00320", "00321", "00322", "00323", "00324", "00325", "00326", "00327", "00330", "00400", "00401", "00403", "00404", "00409", "00411", "00413", "00414", "00415", "00417", "00418", "00419", "00420", "00421", "00422", "00423", "00424", "00425", "00427", "00428", "00429", "00430", "00437", "00438", "00443", "00444", "00445", "00460", "00471", "00472", "00473", "00474", "00475", "00476", "00477"]


#: I codici che l'«Elenco controlli» 2.1 del 20/11/2026 prevede solo verso la PA.
OFFICIAL_PA = ["00302", "00304", "00398", "00399"]


def test_the_catalogue_is_the_official_list_no_more_and_no_less():
    assert sorted(SDI_ERRORS) == sorted(OFFICIAL + OFFICIAL_PA)
    assert "1.9" in SDI_ERRORS_VERIFIED_AGAINST and "2.1" in SDI_ERRORS_VERIFIED_AGAINST


@pytest.mark.parametrize("code", OFFICIAL + OFFICIAL_PA)
def test_every_code_says_what_is_wrong_and_what_to_do(code):
    info = SDI_ERRORS[code]
    assert info.code == code and re.fullmatch(r"\d{5}", code)
    assert len(info.description) > 10 and len(info.hint) > 20
    assert info.family in {"file", "signature", "format", "content", "identity", "uniqueness"}
    assert info.applies_to in {"both", "ordinary", "simplified"}
    assert str(info) == f"[{code}] {info.description}"
    # Uno scarto è un errore del file: ritrasmettere uguale non serve mai.
    assert info.retry is False


def test_codes_are_found_however_they_are_written():
    assert describe_sdi_error("404").code == "00404"
    assert describe_sdi_error(" 00404 ").description == "Fattura duplicata"
    assert describe_sdi_error("0414").code == "00414"
    assert describe_sdi_error("99999") is None and describe_sdi_error(None) is None
    assert describe_sdi_error("EC02") is None


def test_the_mock_and_the_validator_cite_only_codes_that_exist():
    """Un codice scritto in un messaggio e assente dall'elenco è un codice
    inventato: lo si trova cercandoli tutti nel sorgente."""
    source = Path(__file__).parent.parent / "src" / "einvoice"
    cited: set[str] = set()
    for path in (source / "mock" / "sdi.py", source / "countries.py",
                 source / "formats" / "fatturapa.py"):
        cited |= set(re.findall(r"\b00[0-4]\d{2}\b", path.read_text(encoding="utf-8")))
    cited.discard("00000")           # il CAP di un indirizzo estero, non un codice
    assert cited <= set(SDI_ERRORS), sorted(cited - set(SDI_ERRORS))


def test_a_receipt_with_a_bare_code_can_still_be_explained():
    receipt = parse_sdi_receipt(
        b"<NotificaScarto><IdentificativoSdI>1</IdentificativoSdI><ListaErrori><Errore>"
        b"<Codice>00404</Codice></Errore></ListaErrori></NotificaScarto>")
    error = receipt.errors[0]
    assert error.description == ""
    assert describe_sdi_error(error.code).hint.startswith("Esiste già")


@pytest.mark.parametrize(("value", "valid"), [
    ("RSSMRA80A01H501U", True),          # persona fisica
    ("rss mra 80a01 h501u", True),       # come lo si detta
    ("RSSMRA80A01H501X", False),         # carattere di controllo sbagliato
    ("RSSMRA80A01H5L1U", False),         # omocodia: cambia anche il controllo
    ("RSSMRA80A01H5L1F", True),
    ("07643520567", True),               # soggetto diverso da persona fisica
    ("07643520568", False),
    ("RSSMRA80A01H501", False), ("", False), (None, False), ("1234", False),
])
def test_the_codice_fiscale_is_checked_with_its_control_character(value, valid):
    assert validate_codice_fiscale(value) is valid
