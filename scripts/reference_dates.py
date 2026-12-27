#!/usr/bin/env python3
"""L'età dei dati normativi: aliquote, obblighi, bollo, dispositivi di cassa…

    python scripts/reference_dates.py                 # rosso oltre un anno
    python scripts/reference_dates.py --max-age 90    # che cosa rileggere per primo
    python scripts/reference_dates.py --providers     # anche le schede dei fornitori

Un dato invecchia in modo diverso dal codice: non si rompe niente, la risposta smette di
essere vera. Le date sono le costanti ``*_VERIFIED_AS_OF`` accanto ai dati.

I tassi di mora scadono a data fissa: il conto si ferma il 30 giugno o il 31 dicembre finché
non si aggiunge quello nuovo, uscito in Gazzetta. Il comando lo ricorda dal primo giorno e
diventa rosso dopo ``RATE_GRACE_DAYS``.
"""

from __future__ import annotations

import argparse
import ast
from datetime import date
from pathlib import Path

SOURCES = Path(__file__).resolve().parent.parent / "src" / "einvoice"

#: Il comunicato del Ministero più tardivo in tabella è del 17 marzo (2025): 76 giorni.
RATE_GRACE_DAYS = 90


def verified_dates(root: Path = SOURCES) -> dict[str, date]:
    """``{"rates.RATES_VERIFIED_AS_OF": data}``, letto dai sorgenti."""
    found: dict[str, date] = {}
    for path in sorted(root.rglob("*.py")):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.endswith("_VERIFIED_AS_OF"):
                    numbers = [arg.value for arg in node.value.args if isinstance(arg, ast.Constant)]
                    module = ".".join(path.relative_to(root).with_suffix("").parts)
                    found[f"{module}.{target.id}"] = date(*(int(str(number)) for number in numbers))
    return found


def provider_dates() -> dict[str, date]:
    """Il giorno più vecchio fra quelli scritti nella scheda di ogni fornitore."""
    from einvoice.transport.providers import PROVIDER_PRESETS

    found: dict[str, date] = {}
    for key, preset in PROVIDER_PRESETS.items():
        days = [date.fromisoformat(str(day)) for day in (preset.docs_verified_on, preset.sandbox_verified_on) if day]
        if days:
            found[f"fornitore {key}"] = min(days)
    return found


def missing_rates(today: date) -> dict[str, int]:
    """I tassi di mora che oggi mancano, con i giorni passati dall'ultimo noto."""
    from einvoice.payments import InterestBasis, rates_known_until

    known = {"tasso BCE del semestre": rates_known_until(InterestBasis.COMMERCIAL),
             "saggio legale dell'anno": rates_known_until(InterestBasis.LEGAL)}
    return {name: (today - last).days for name, last in known.items() if last < today}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Età dei dati normativi.")
    parser.add_argument("--max-age", type=int, default=365, metavar="GIORNI")
    parser.add_argument("--providers", action="store_true", help="anche le schede dei fornitori")
    args = parser.parse_args(argv)
    dates = verified_dates() | (provider_dates() if args.providers else {})
    today = date.today()
    stale = 0
    for name, day in sorted(dates.items(), key=lambda item: item[1]):
        age = (today - day).days
        stale += age > args.max_age
        print(f"{'✗' if age > args.max_age else ' '} {day}  {age:4d} giorni  {name}")
    if stale:
        print(f"{stale} da rileggere sulle fonti ufficiali: poi si corregge il dato e si sposta la data.")
    missing = missing_rates(today)
    for name, days in missing.items():
        print(f"{'✗' if days > RATE_GRACE_DAYS else '!'} {name}: manca da {days} giorni. Si aggiunge in "
              "src/einvoice/_interest.py quando esce in Gazzetta (docs/RELEASING.md).")
    late = any(days > RATE_GRACE_DAYS for days in missing.values())
    return 1 if stale or late or not dates else 0


if __name__ == "__main__":
    raise SystemExit(main())
