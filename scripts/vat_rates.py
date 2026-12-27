#!/usr/bin/env python3
"""Confronta le aliquote del pacchetto con TEDB, la banca dati IVA della Commissione europea.

    python scripts/vat_rates.py                      # le aliquote in vigore oggi
    python scripts/vat_rates.py --date 2027-07-01    # quelle già pubblicate per quel giorno
    python scripts/vat_rates.py --categories         # anche le voci con un'aliquota diversa
    python scripts/vat_rates.py --file risposta.xml  # una risposta salvata, senza rete

Rosso quando un Paese dell'Unione ha un'aliquota in più o in meno. Le voci si elencano e
basta: una categoria di TEDB copre casi che la fattura non distingue, e TEDB a volte tace.
Prima di correggere ``src/einvoice/rates.py`` si legge la legge del Paese.

Svizzera e Regno Unito non sono in TEDB: ESTV e gov.uk si guardano a mano.
"""

from __future__ import annotations

import argparse
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from einvoice._xml import parse_untrusted
from einvoice.rates import COUNTRY_RATES, ProductCategory, categories_for

SERVICE = "https://ec.europa.eu/taxation_customs/tedb/ws/"
ACTION = "urn:ec.europa.eu:taxud:tedb:services:v1:VatRetrievalService/RetrieveVatRates"
MESSAGE = "urn:ec.europa.eu:taxud:tedb:services:v1:IVatRetrievalService"
TYPES = f"{{{MESSAGE}:types}}"
MAX_ANSWER = 20_000_000

#: Il pacchetto usa ISO 3166, TEDB il codice IVA.
TEDB_CODES = {"GR": "EL"}
OUTSIDE_THE_UNION = frozenset({"CH", "GB", "US"})

#: Righe di TEDB che non dicono un'aliquota. ``EXEMPTED`` lo è: è lo zero con detrazione.
NOT_A_RATE = frozenset({"NOT_APPLICABLE", "OUT_OF_SCOPE"})
#: Aliquote di un solo territorio: Corsica, Azzorre, isole dell'Egeo…
REGIONAL = "REGION"
CANARY_ISLANDS = "Canary Islands"

#: Aliquote che ci sono anche se TEDB tace.
MISSING_IN_TEDB = {("IE", Decimal("4.8")): "bestiame, VATCA 2010 s. 46(1)(d)"}

#: Voci già lette sulla legge del Paese il 26 dicembre 2026.
SETTLED = {
    ("AT", ProductCategory.PASSENGER_TRANSPORT): "TEDB indica solo i voli interni e i treni internazionali",
    ("AT", ProductCategory.PHARMACEUTICALS): "TEDB indica solo contraccettivi e igiene femminile",
    ("ES", ProductCategory.PHARMACEUTICALS): "medicinali per uso umano: Ley 37/1992, art. 91.Dos.1.3.º",
    ("FR", ProductCategory.WATER): "acqua in rete al 5,5%: BOI-TVA-LIQ-30-10-10, § 100",
    ("HU", ProductCategory.NEWSPAPERS): "TEDB indica solo i quotidiani",
    ("IE", ProductCategory.AGRICULTURAL_INPUTS): "concimi, mangimi, sementi: VATCA 2010, Sch. 2 par. 12",
    ("IE", ProductCategory.REPAIR_SERVICES): "ogni bene mobile: VATCA 2010, Sch. 3 par. 20",
}

_P = ProductCategory
_PRINTED = ("LOAN_LIBRARIES", "BOOKS")
_DWELLINGS = ("PRIVATE_DWELLINGS", "RENOVATION", "RESIDENTIAL_RENOVATION", "NON_OWNED_RESIDENCY_RENOVATION")
TEDB_CATEGORIES: dict[ProductCategory, tuple[str, ...]] = {
    _P.FOODSTUFFS: ("FOODSTUFFS",),
    _P.WATER: ("SUPPLY_WATER",),
    _P.PHARMACEUTICALS: ("PHARMACEUTICAL_PRODUCTS",),
    _P.MEDICAL_EQUIPMENT: ("MEDICAL_EQUIPMENT",),
    _P.PASSENGER_TRANSPORT: ("TRANSPORT_PASSENGERS",),
    _P.BOOKS: _PRINTED,
    _P.EBOOKS: _PRINTED,
    _P.NEWSPAPERS: ("NEWSPAPERS", "PERIODICALS", "LOAN_LIBRARIES"),
    _P.CULTURAL_ADMISSION: ("CULTURAL_EVENTS", "EVENT_ACCESS", "THEATRE_PERFORMANCES"),
    _P.SPORTING_ADMISSION: ("SPORTING_EVENTS", "ADMISSION_SPORTING_EVENTS", "SPORTING_FACILITY_ACCESS"),
    _P.ACCOMMODATION: ("ACCOMMODATION", "HOLIDAY_ACCOMMODATION"),
    _P.RESTAURANT: ("RESTAURANT", "FOOD_SERVICE"),
    _P.SOCIAL_HOUSING: ("HOUSING_PROVISION",),
    _P.CONSTRUCTION_RENOVATION: _DWELLINGS,
    _P.AGRICULTURAL_INPUTS: ("AGRICULTURAL_PRODUCTION", "CERTAIN_AGRICULTURAL_INPUT", "CHEMICAL_FERTILISERS"),
    _P.ELECTRICITY: ("SUPPLY_ELECTRICITY",),
    _P.NATURAL_GAS: ("SUPPLY_GAS",),
    _P.DISTRICT_HEATING: ("SUPPLY_HEATING",),
    _P.CHILDRENS_CLOTHING: ("CHILD_WEAR",),
    _P.HAIRDRESSING: ("HAIRDRESSING",),
    _P.REPAIR_SERVICES: ("CLOTHING_REPAIR", "SHOES_REPAIR"),
    _P.SOCIAL_SERVICES: ("SOCIAL_WELLBEING",),
}


@dataclass
class State:
    """Quello che TEDB dice di un Paese."""

    rates: set[Decimal] = field(default_factory=set)
    by_category: dict[str, set[Decimal]] = field(default_factory=lambda: defaultdict(set))


def members() -> list[str]:
    """I Paesi del pacchetto che stanno nell'Unione, con il nostro codice."""
    return sorted(set(COUNTRY_RATES) - OUTSIDE_THE_UNION)


def request_body(day: date) -> bytes:
    codes = "".join(f"<t:isoCode>{TEDB_CODES.get(code, code)}</t:isoCode>" for code in members())
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"'
        f' xmlns:m="{MESSAGE}" xmlns:t="{MESSAGE}:types"><s:Body><m:retrieveVatRatesReqMsg>'
        f"<t:memberStates>{codes}</t:memberStates><t:situationOn>{day.isoformat()}</t:situationOn>"
        "</m:retrieveVatRatesReqMsg></s:Body></s:Envelope>"
    ).encode()


def ask(day: date) -> bytes:
    """La risposta del servizio pubblico: niente credenziali, poco più di 1,5 MB."""
    headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{ACTION}"'}
    request = urllib.request.Request(SERVICE, data=request_body(day), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=90) as answer:
            body: bytes = answer.read(MAX_ANSWER + 1)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise SystemExit(f"TEDB non risponde: {exc}. Con un errore di certificato si indicano a Python "
                         "le autorità aggiornate, per esempio SSL_CERT_FILE=$(python -m certifi).") from exc
    if len(body) > MAX_ANSWER:
        raise SystemExit("TEDB: risposta troppo grande")
    return body


def read_answer(data: bytes) -> dict[str, State]:
    """La risposta di TEDB per Paese, con il nostro codice."""
    ours = {theirs: code for code, theirs in TEDB_CODES.items()}
    found: dict[str, State] = defaultdict(State)
    for row in parse_untrusted(data).iter(f"{TYPES}vatRateResults"):
        value = row.findtext(f"{TYPES}rate/{TYPES}value")
        category = row.findtext(f"{TYPES}category/{TYPES}identifier") or ""
        comment = row.findtext(f"{TYPES}comment") or ""
        if value is None or category == REGIONAL or row.findtext(f"{TYPES}rate/{TYPES}type") in NOT_A_RATE:
            continue
        if not category and CANARY_ISLANDS in comment:
            continue
        code = row.findtext(f"{TYPES}memberState") or ""
        state = found[ours.get(code, code)]
        state.rates.add(Decimal(value))
        if category:
            state.by_category[category].add(Decimal(value))
    return dict(found)


def different_rates(answer: dict[str, State]) -> list[str]:
    """Le aliquote che ha solo uno dei due. Lo zero non si guarda: TEDB lo scrive a tratti."""
    lines = []
    for code in members():
        if code not in answer:
            lines.append(f"{code}: TEDB non ha risposto")
            continue
        held = {entry.rate for entry in COUNTRY_RATES[code]} - {Decimal(0)}
        theirs = answer[code].rates - {Decimal(0)}
        lines += [f"{code}: TEDB ha il {_text(rate)}%, il pacchetto no" for rate in sorted(theirs - held)]
        lines += [f"{code}: il pacchetto ha il {_text(rate)}%, TEDB no" for rate in sorted(held - theirs)
                  if (code, rate) not in MISSING_IN_TEDB]
    return lines


def different_categories(answer: dict[str, State]) -> list[str]:
    """Le voci la cui aliquota non è fra quelle che TEDB dà per la stessa cosa."""
    lines = []
    for code in (code for code in members() if code in answer):
        for category, rate in categories_for(code).items():
            names = TEDB_CATEGORIES.get(category, ())
            theirs = set().union(*(answer[code].by_category.get(name, set()) for name in names))
            if theirs and rate not in theirs:
                known = SETTLED.get((code, category))
                lines.append(f"{code} {category.value}: pacchetto {_text(rate)}, TEDB "
                             f"{' / '.join(map(_text, sorted(theirs)))}" + (f"  (già letta: {known})" if known else ""))
    return lines


def _text(rate: Decimal) -> str:
    return f"{rate.normalize():f}".replace(".", ",")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Le aliquote del pacchetto e quelle di TEDB.")
    parser.add_argument("--date", type=date.fromisoformat, default=date.today(), metavar="AAAA-MM-GG")
    parser.add_argument("--file", type=Path, metavar="XML", help="una risposta di TEDB già salvata")
    parser.add_argument("--categories", action="store_true", help="elenca anche le voci diverse")
    args = parser.parse_args(argv)
    answer = read_answer(args.file.read_bytes() if args.file else ask(args.date))
    if args.categories:
        print("\n".join(different_categories(answer)) or "nessuna voce diversa")
    wrong = different_rates(answer)
    for line in wrong:
        print(line, file=sys.stderr)
    if not wrong:
        print(f"{len(answer)} Paesi: stesse aliquote")
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
