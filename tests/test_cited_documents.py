"""I numeri di fattura nelle causali vere, che nessuno copia come sono.

``declared_documents`` decide a quale fattura va un bonifico (art. 1193 c.1 c.c.):
un abbinamento sbagliato è peggio di nessun abbinamento. Riconosce quindi una
fattura scritta in un altro modo solo quando il testo la chiama fattura, il numero
è tutto e il candidato è uno solo.
"""
from __future__ import annotations

import time

import pytest

from einvoice.payments import declared_documents

OPEN = ["FT-2026-0009", "FT-2026-0010", "FT-2026-0011", "FT-2026-0090", "FT-2026-0109",
        "FT-2025-0009", "FT-2026-0310"]


@pytest.mark.parametrize("text", [
    "fatt. 9/2026",
    "FT2026 0009",
    "ft-2026-0009",
    "Ft 2026/9",
    "FT.2026-9",
    "FT_2026_0009",
    "FT – 2026 – 0009",
    "FT20260009",
    "fatt9/2026",
    "SALDO FATTURA N.9/2026 GRAZIE",
    "saldo fattura n. 0009 / 2026",
    "pag. fatt.n° 0009/2026",
    "Fatt.ra nr. 9/2026",
    "f.tta 9/2026",
    "vs. fattura di vendita n. 9/2026",
    "Fattura nr 9 del 10/03/2026",
    "FATT. 9 DEL 10.3.26",
    "fattura 9 del 10 marzo 2026",
    "fattura 9 del 2026",
    "fatt. 9/26",
    "Invoice no. 9/2026",
    "Rechnung 2026-9",
    "fatt. 9/2026-saldo",
    "FATT.9/2026SALDO",
    "(fatt. 9/2026)",
])
def test_the_ways_people_write_the_same_invoice(text: str):
    assert declared_documents(text, OPEN) == ("FT-2026-0009",)


@pytest.mark.parametrize("text", [
    "canone 9/2026",                 # settembre, non la fattura 9
    "affitto mese 9/2026",
    "rata 9/2026",
    "Saldo n. 9/2026",               # n. di che cosa?
    "ordine n. 9/2026",
    "ddt 9/2026",
    "NC 9/2026",
    "nota di credito 9/2026",
    "fattura proforma 9/2026",
    "fattura 10/9/2026",             # una data
    "fattura del 9/2026",
    "saldo fatture 9/2026",          # le fatture di settembre
    "fatt. 9",                       # di quale anno?
    "fatt. 2026",
    "fatt. 9/2024",
    "fatt. 19/2026",
    "fatt. 9/20261",
    "fatt. 9/2026/B",
    "fatt. 9/2026-B",
    "fatt. 9B/2026",
    "fatt. B-9/2026",
    "fatt. 9-26",
    "fatt. 26/9",
    "fatt. 9-12/2026",               # da 9 a 12? 9 e 12?
    "fatt. 9/2026-12/2026",
    "fatt. 9/2026 - 12/2026",
    "fatture dal 9/2026 al 12/2026",
    "ft 9 10/2026",                  # la 9 di ottobre, o la 9 e la 10
    "fattura 9, 10/2026",
    "soft 9/2026",
    "loft9/2026",
    "bonifico 1.220,00 CRO 20260009123",
    "",
])
def test_what_could_mean_something_else_is_left_alone(text: str):
    assert declared_documents(text, OPEN) == ()


@pytest.mark.parametrize(("text", "found"), [
    ("fatt. 9/2026 e 10/2026", ("FT-2026-0009", "FT-2026-0010")),
    ("fatt. 10/2026 9/2026", ("FT-2026-0010", "FT-2026-0009")),
    ("saldo fatture 9/2026, 10/2026; 11/2026", ("FT-2026-0009", "FT-2026-0010", "FT-2026-0011")),
    ("fatture nn. 9, 10 e 11/2026", ("FT-2026-0009", "FT-2026-0010", "FT-2026-0011")),
    ("fatt. 9 del 10/03/2026 e 10 del 2/4/2026", ("FT-2026-0009", "FT-2026-0010")),
    ("ft 9/2026 + ft 10/2026", ("FT-2026-0009", "FT-2026-0010")),
    ("fatt. 9/2026 e canone 10/2026", ("FT-2026-0009",)),
    ("fatt. 9/2026 e 10", ("FT-2026-0009",)),
    ("fatt. 9/2026, 1.220,00 euro", ("FT-2026-0009",)),
    ("fatt. 9/2026 e di nuovo ft 2026-0009", ("FT-2026-0009",)),
    # L'ordine è quello di chi paga, anche fra una scrittura identica e una no.
    ("fatt. 11/2026, FT-2026-0009", ("FT-2026-0011", "FT-2026-0009")),
])
def test_several_invoices_in_one_transfer(text: str, found: tuple[str, ...]):
    assert declared_documents(text, OPEN) == found


def test_two_candidates_that_read_the_same_give_no_result():
    assert declared_documents("fatt. 9/2026", ["FT-2026-0009", "FT-9/2026"]) == ()
    assert declared_documents("fatt. 9/2026", ["FT-2026-0009", "FT-2026-009"]) == ()
    # Scritto per intero, il numero è di uno solo.
    assert declared_documents("saldo FT-2026-0009", ["FT-2026-0009", "FT-2026-009"]) == (
        "FT-2026-0009",)
    assert declared_documents("fatt. 9/2026", ["9/2026", "FT-2026-0009"]) == ("9/2026",)
    assert declared_documents("fatt. 9/2026", ["9", "FT-2026-0009"]) == ("9",)
    # La stessa partita due volte (una fattura a rate) non è un'ambiguità.
    assert declared_documents("fatt. 9/2026", ["FT-2026-0009"] * 3) == ("FT-2026-0009",)


def test_a_section_letter_is_part_of_the_number():
    sections = ["A-9/2026", "B-9/2026", "PA/10/2026"]
    assert declared_documents("fatt. 9/2026", sections) == ()
    assert declared_documents("fatt. 9/2026", ["B-9/2026"]) == ()
    assert declared_documents("fatt. b 9/2026", sections) == ("B-9/2026",)
    assert declared_documents("fatt. 9/B/2026", sections) == ("B-9/2026",)
    assert declared_documents("fatt. 9/2026/a", sections) == ("A-9/2026",)
    assert declared_documents("saldo pa 10-2026", sections) == ("PA/10/2026",)


def test_the_own_prefix_of_a_document_names_it_without_the_word_invoice():
    numbers = ["NC-2026-0009", "FT-2026-0009", "FPR 12/26", "E-3/2026"]
    assert declared_documents("storno nc 9/2026", numbers) == ("NC-2026-0009",)
    assert declared_documents("fpr12/26", numbers) == ("FPR 12/26",)
    assert declared_documents("FPR 12/2026", numbers) == ("FPR 12/26",)
    # «e» è una congiunzione prima di essere un sezionale.
    assert declared_documents("acconto e 3/2026", numbers) == ()


def test_numbers_without_a_year():
    numbers = ["FT-9", "FT-0010", "FT-2026-0011"]
    assert declared_documents("fatt. n. 9", numbers) == ("FT-9",)
    assert declared_documents("fattura 10 del 12/05/2026", numbers) == ("FT-0010",)
    assert declared_documents("fatt. 9/2026", numbers) == ()
    assert declared_documents("fattura 9 del 10/03/2026", ["FT-9", "FT-2026-0009"]) == ()


def test_what_may_be_a_date_is_not_a_number_in_three_parts():
    numbers = ["01/0009/2026"]                  # sede 1, fattura 9
    assert declared_documents("fatt. 1-0009-2026", numbers) == ("01/0009/2026",)
    assert declared_documents("fattura 1/9/2026", numbers) == ()
    assert declared_documents("fattura 2/9/2026", ["02-09-2026"]) == ()
    assert declared_documents("fatt. 10/3/2026, ft 9/2026", OPEN) == ("FT-2026-0009",)


def test_a_number_written_without_separators():
    assert declared_documents("fatt. 9/2026", ["20260009", "20260010"]) == ("20260009",)
    # Tre cifre sono un numero, non «1/12».
    assert declared_documents("fatt. 112", ["1/12", "FT-11/2"]) == ()


@pytest.mark.parametrize("text", [
    "ft " * 100_000, "ft 9/" * 60_000, "9/2026 " * 50_000, "fatt. " + "9, " * 100_000 + "10/2026",
    "ft" + " " * 300_000 + "9/2026", "f" * 300_000, "ft " + "9" * 300_000, "a1" * 150_000,
    "fatt. n. " + "A-" * 150_000, "fatt. 9 del " + "1 " * 150_000,
])
def test_a_hostile_description_costs_little(text: str):
    started = time.perf_counter()
    declared_documents(text, OPEN)
    assert time.perf_counter() - started < 3


def test_a_ledger_of_thousands_of_open_items_stays_fast():
    numbers = [f"FT-2026-{n:04d}" for n in range(1, 5001)]
    started = time.perf_counter()
    for n in range(1, 201):
        assert declared_documents(f"saldo fatt. {n}/2026", numbers) == (f"FT-2026-{n:04d}",)
    assert time.perf_counter() - started < 5
