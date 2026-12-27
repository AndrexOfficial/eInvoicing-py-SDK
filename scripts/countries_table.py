#!/usr/bin/env python3
"""Scrive la tabella di ``docs/COUNTRIES.md`` dai profili dei Paesi.

    python scripts/countries_table.py --write   # la riscrive
    python scripts/countries_table.py --check   # rosso se la pagina non è aggiornata

I dati stanno in ``src/einvoice/countries.py`` e ``rates.py``. Il testo della pagina fuori
dai due segni resta com'è.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from einvoice.countries import CountryProfile, profile_for, supported_countries

PAGE = Path(__file__).resolve().parent.parent / "docs" / "COUNTRIES.md"
BEGIN = "<!-- inizio della tabella scritta da scripts/countries_table.py -->"
END = "<!-- fine della tabella scritta da scripts/countries_table.py -->"
HEADER = ("ISO", "Paese", "Formato", "Rete", "B2G", "B2B", "Tax-id", "Aliquote", "Valuta", "Coperto")


def row(profile: CountryProfile) -> tuple[str, ...]:
    regime = profile.regime
    standard = profile.default_standard
    if regime.b2g_standard and regime.b2g_standard != standard:
        standard = f"{standard} ({regime.b2g_standard} B2G)"
    rates = " / ".join(rate for rate in profile.vat_rates if rate != "0")
    covered = "✅" if regime.covered_by_this_package else f"⚠️ {regime.national_format}"
    return (profile.code, profile.name, standard, regime.network, regime.b2g, regime.b2b,
            profile.tax_id_validation, rates or "—", profile.currency_hint, covered)


def table() -> str:
    """La tabella, in Markdown."""
    rows = [HEADER, *(row(profile_for(code)) for code in supported_countries())]
    lines = [f"| {' | '.join(cells)} |" for cells in rows]
    return "\n".join([lines[0], "|" + "---|" * len(HEADER), *lines[1:]])


def page(text: str) -> str:
    """``text`` con la tabella di adesso fra i due segni."""
    before, begin, rest = text.partition(BEGIN)
    _, end, after = rest.partition(END)
    if not begin or not end:
        raise SystemExit(f"{PAGE.name}: mancano i segni fra cui scrivere la tabella")
    return f"{before}{BEGIN}\n\n{table()}\n\n{END}{after}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tabella dei Paesi in docs/COUNTRIES.md.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="rosso se la pagina non è aggiornata")
    mode.add_argument("--write", action="store_true", help="riscrive la pagina")
    args = parser.parse_args(argv)
    saved = PAGE.read_text(encoding="utf-8")
    current = page(saved)
    if args.write:
        PAGE.write_text(current, encoding="utf-8")
        print(f"scritto {PAGE.name}: {len(supported_countries())} Paesi")
        return 0
    if saved != current:
        print("docs/COUNTRIES.md non è aggiornata: python scripts/countries_table.py --write")
        return 1
    print("docs/COUNTRIES.md aggiornata")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
