#!/usr/bin/env python3
"""Scrive le tabelle di ``docs/PROVIDERS.md`` dalle schede dei fornitori.

    python scripts/providers_table.py --write   # le riscrive
    python scripts/providers_table.py --check   # rosso se la pagina non è aggiornata

I dati stanno in ``src/einvoice/transport/presets/``: qui non si scrive nessun fatto. Il
testo della pagina fuori dai due segni resta com'è.
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from collections.abc import Iterable
from datetime import date
from pathlib import Path

from einvoice.transport.presets.model import PROVIDER_KINDS, ProviderPreset
from einvoice.transport.providers import PROVIDER_PRESETS

PAGE = Path(__file__).resolve().parent.parent / "docs" / "PROVIDERS.md"
BEGIN = "<!-- inizio delle tabelle scritte da scripts/providers_table.py -->"
END = "<!-- fine delle tabelle scritte da scripts/providers_table.py -->"

_COUNTRIES = {"EU": "Europa", "global": "mondo"}
_FORMATS = {"fatturapa": "FatturaPA", "ubl": "UBL", "cii": "CII", "ksef": "FA(3)",
            "facturae": "Facturae", "verifactu": "VERI*FACTU"}
_SANDBOX = {
    "public": "indirizzo pubblico",
    "credentials": "stesso indirizzo, credenziali di prova",
    "private": "indirizzo dato dal fornitore",
    "none": "non c'è",
    "unknown": "non documentato",
}
_ACCESS = {"open": "aperto a tutti", "signup": "registrazione", "request": "su richiesta",
           "accreditation": "accreditamento", "membership": "membri della rete"}
_KINDS = {
    "sdi_intermediary": "Intermediari SdI",
    "national_portal": "Portali e canali nazionali",
    "access_point": "Access Point Peppol e reti",
    "accounting_platform": "Gestionali",
    "compliance_suite": "Suite di conformità multi-paese",
}
_NOTIFICATIONS = {"webhook": "webhook", "polling": "si chiede lo stato", "both": "webhook, o si chiede lo stato",
                  "mailbox": "messaggi nella casella", "answer": "nella risposta all'invio", "none": "nessuna",
                  "unknown": ""}
_PERIODS = {"second": "secondo", "minute": "minuto", "hour": "ora", "day": "giorno", "month": "mese",
            "year": "anno"}
_MANY = {"second": "secondi", "minute": "minuti", "hour": "ore", "day": "giorni", "month": "mesi", "year": "anni"}


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|") or "—"


def _day(value: str | None) -> str:
    return date.fromisoformat(value).strftime("%d/%m/%Y") if value else "sito, senza data"


def _source(url: str, day: str | None) -> str:
    return f"[{_day(day)}]({url})" if url else "—"


def _row(cells: Iterable[str]) -> str:
    return f"| {' | '.join(_cell(cell) for cell in cells)} |"


def _table(header: tuple[str, ...], rows: Iterable[Iterable[str]]) -> list[str]:
    return [_row(header), "|" + "---|" * len(header), *(_row(row) for row in rows)]


def _countries(preset: ProviderPreset) -> str:
    return ", ".join(_COUNTRIES.get(code, code) for code in preset.countries)


def integration(preset: ProviderPreset) -> str:
    """Che cosa succede usandolo da qui, senza abbellirlo."""
    if preset.is_manual:
        return "il file si consegna a mano"
    if preset.missing_adapter:
        return f"non ancora: {preset.missing_adapter}"
    if preset.incompatible_national_format:
        return f"non ancora: accetta solo {preset.incompatible_national_format}"
    if preset.endpoints_verified:
        return "**pronto**"
    if preset.transport != "hub":
        return "trasporto dedicato" + (", con l'indirizzo dato dal canale" if preset.needs_base_url else "")
    return "da completare con il contratto" + (" e l'indirizzo" if preset.needs_base_url else "")


def _access(preset: ProviderPreset) -> str:
    words = _ACCESS[preset.sandbox_access] if preset.sandbox_access else ""
    if preset.sandbox_signup_url:
        return f"[{words or 'pagina di accesso'}]({preset.sandbox_signup_url})"
    return words


def _summary(presets: list[ProviderPreset]) -> list[str]:
    here = Counter(re.split(r"[:,]| con ", integration(preset))[0].strip("*") for preset in presets)
    states = Counter(preset.sandbox_status for preset in presets)
    return [f"Sono **{len(presets)}**.", "",
            *_table(("Da qui", "Quanti"), ((words, str(count)) for words, count in here.most_common())), "",
            *_table(("Ambiente di prova del fornitore", "Quanti"),
                    ((words, str(states[status])) for status, words in _SANDBOX.items()))]


def _by_country(presets: list[ProviderPreset]) -> list[str]:
    markets: dict[str, list[str]] = {}
    for preset in presets:
        for code in preset.countries:
            markets.setdefault(code, []).append(f"`{preset.key}`")
    order = sorted(markets, key=lambda code: (code in _COUNTRIES, code))
    return _table(("Paese", "Fornitori"), ((_COUNTRIES.get(code, code), ", ".join(markets[code])) for code in order))


def _by_kind(presets: list[ProviderPreset]) -> list[str]:
    lines: list[str] = []
    for kind, title in _KINDS.items():
        rows = ((f"{preset.name} `{preset.key}`", _countries(preset), _FORMATS.get(preset.renderer, preset.renderer),
                 _SANDBOX[preset.sandbox_status], _access(preset),
                 _source(preset.sandbox_source or preset.docs_url,
                         preset.sandbox_verified_on or preset.docs_verified_on),
                 integration(preset))
                for preset in presets if preset.kind == kind)
        header = ("Fornitore", "Paesi", "Formato", "Ambiente di prova", "Si ottiene", "Fonte", "Da qui")
        lines += ["", f"### {title}", "", *_table(header, rows)]
    return lines


def _limits(preset: ProviderPreset) -> str:
    return "; ".join(
        f"{limit.requests} {'richiesta' if limit.requests == 1 else 'richieste'} ogni "
        f"{_PERIODS[limit.per] if limit.every == 1 else f'{limit.every} {_MANY[limit.per]}'}"
        f"{f' ({limit.scope})' if limit.scope else ''}"
        for limit in preset.rate_limits)


def _signature(preset: ProviderPreset) -> str:
    sign = preset.webhook_signature
    return f"{sign.algorithm}, `{sign.header}`" if sign else ""


def _operations(presets: list[ProviderPreset]) -> list[str]:
    known = [preset for preset in presets
             if preset.notifications != "unknown" or preset.rate_limits or preset.webhook_signature
             or preset.idempotency or preset.document_lookup]
    rows = ((f"`{preset.key}`", _NOTIFICATIONS[preset.notifications], _signature(preset), _limits(preset),
             "sì" if preset.idempotency else "", "sì" if preset.document_lookup else "") for preset in known)
    header = ("Fornitore", "Esiti", "Firma delle notifiche", "Limiti", "Chiave di idempotenza",
              "Ricerca di un documento inviato")
    return _table(header, rows)


#: Le colonne della tabella delle operazioni.
_ABILITIES = {"send": "Manda", "status": "Stato", "notify": "Notifiche", "recover": "Ritrova un invio",
              "receive": "Riceve", "confirm": "Segna come presa", "evidence": "Prove", "respond": "Risponde"}


def _ability(preset: ProviderPreset, name: str) -> str:
    if name not in preset.operations:
        return "—"
    return "scrive il file" if name == "send" and preset.is_manual else "sì"


def _abilities(presets: list[ProviderPreset]) -> list[str]:
    """Che cosa sa fare il pacchetto con ognuno, dal codice degli adattatori. Chi non riceve ancora
    le fatture da qui (:func:`integration` dice perché) non c'è."""
    known = [preset for preset in presets if "send" in preset.operations]
    counts = ["", *(str(sum(name in preset.operations for preset in known)) for name in _ABILITIES)]
    rows = [[f"{preset.name} `{preset.key}`", *(_ability(preset, name) for name in _ABILITIES)] for preset in known]
    return _table(("Fornitore", *_ABILITIES.values()), [["**Quanti**", *counts[1:]], *rows])


def tables() -> str:
    """Le tabelle, in Markdown."""
    missing = PROVIDER_KINDS.keys() - _KINDS.keys()
    if missing:
        raise SystemExit(f"categorie senza un titolo: {', '.join(sorted(missing))}")
    presets = sorted(PROVIDER_PRESETS.values(), key=lambda preset: preset.name.lower())
    parts = [*_summary(presets), "", "## Per paese", "", *_by_country(presets),
             "", "## Per categoria", *_by_kind(presets),
             "", "## Che cosa si fa da qui", "",
             "Sono le `transport.operations` di ogni fornitore: ciò che il pacchetto sa fare con lui. "
             "Ciò che il fornitore offre è in `preset.supports`. "
             "Come si usano è in [RECEIVING.md](RECEIVING.md) e in [TRANSPORT.md](TRANSPORT.md).",
             "", *_abilities(presets),
             "", "## Esiti, limiti e riprese", "",
             "Solo i fornitori di cui si è letta la documentazione. Una casella vuota vuol dire che non lo dice.",
             "", *_operations(presets)]
    return "\n".join(parts)


def page(text: str) -> str:
    """``text`` con le tabelle di adesso fra i due segni."""
    before, begin, rest = text.partition(BEGIN)
    _, end, after = rest.partition(END)
    if not begin or not end:
        raise SystemExit(f"{PAGE.name}: mancano i segni fra cui scrivere le tabelle")
    return f"{before}{BEGIN}\n\n{tables()}\n\n{END}{after}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tabelle dei fornitori in docs/PROVIDERS.md.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="rosso se la pagina non è aggiornata")
    mode.add_argument("--write", action="store_true", help="riscrive la pagina")
    args = parser.parse_args(argv)
    saved = PAGE.read_text(encoding="utf-8")
    current = page(saved)
    if args.write:
        PAGE.write_text(current, encoding="utf-8")
        print(f"scritto {PAGE.name}: {len(PROVIDER_PRESETS)} fornitori")
        return 0
    if saved != current:
        print("docs/PROVIDERS.md non è aggiornata: python scripts/providers_table.py --write")
        return 1
    print("docs/PROVIDERS.md aggiornata")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
