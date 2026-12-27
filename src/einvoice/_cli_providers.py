"""I comandi sui fornitori: ``providers`` e ``check-provider``.

``providers`` dice che cosa si sa di ognuno, ``check-provider`` che cosa farebbe
un invio con una configurazione. Nessuno dei due manda un documento.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from .errors import ProviderConfigError
from .i18n import available_locales
from .transport import (
    PROVIDER_KINDS,
    PROVIDER_PRESETS,
    TEST,
    Environment,
    ProviderPreset,
    available_providers,
    check_provider,
    preset_for,
    providers_for_country,
    providers_of_kind,
)

__all__ = ["add_providers", "add_check_provider"]

EXIT_OK, EXIT_INVALID, EXIT_USAGE = 0, 1, 2

#: Le stesse parole di ``SANDBOX_STATUSES`` e ``SANDBOX_ACCESS``, in una colonna.
_TEST = {"public": "pubblica", "credentials": "credenziali", "private": "riservata", "none": "no",
         "unknown": "?"}
_ACCESS = {"open": "aperto", "signup": "libero", "request": "a richiesta", "accreditation": "accreditati",
           "membership": "membri"}

#: Argomenti di ``check_provider`` che non sono credenziali.
_NOT_CREDENTIALS = frozenset({"environment", "sandbox", "access", "scenario", "wire", "on_request"})


# ── providers ──────────────────────────────────────────────────────────


def add_providers(sub: Any) -> None:
    parser = sub.add_parser("providers", help="piattaforme di e-invoicing supportate")
    parser.add_argument("key", nargs="?", help="dettaglio di una piattaforma, in JSON")
    parser.add_argument("--country", help="filtra per paese (es. IT, FR, CH)")
    parser.add_argument("--kind", help="filtra per categoria (vedi --kinds)")
    parser.add_argument("--sandbox", action="store_true",
                        help="di ogni piattaforma l'ambiente di prova, come ci si entra e dove è scritto")
    parser.add_argument("--json", action="store_true", help="le stesse cose in JSON, con fonti e date")
    parser.add_argument("--setup", action="store_true",
                        help="istruzioni di configurazione per quella piattaforma")
    parser.add_argument("--lang", default=None, choices=available_locales(),
                        help="lingua delle etichette (default: en)")
    parser.add_argument("--kinds", action="store_true", help="elenca le categorie disponibili")
    parser.set_defaults(func=cmd_providers)


def cmd_providers(args: argparse.Namespace) -> int:
    """List the e-invoicing platforms with a ready-made preset."""
    if args.setup and not args.key:
        # A flag that silently does nothing is worse than one that refuses:
        # `providers --setup` used to print the plain table, which looks like
        # the guide simply has nothing to say about any of them.
        print("providers: --setup richiede una piattaforma, es. "
              "`einvoice providers aruba --setup`", file=sys.stderr)
        return EXIT_USAGE
    if args.kinds:
        for kind, description in sorted(PROVIDER_KINDS.items()):
            print(f"{kind:<20} {len(providers_of_kind(kind)):>3}  {description}")
        return EXIT_OK
    if args.key and args.setup:
        return _print_setup_guide(args.key, args.lang, as_json=args.json)
    if args.key and args.sandbox and not args.json:
        _print_sandbox(preset_for(args.key))
        return EXIT_OK
    if args.key:
        return _print_json(preset_for(args.key).to_dict())

    presets = _chosen(args)
    if args.json:
        return _print_json([preset.to_dict() for preset in presets])
    if args.sandbox:
        for preset in presets:
            _print_sandbox(preset)
        return EXIT_OK
    _print_table(presets)
    return EXIT_OK


def _chosen(args: argparse.Namespace) -> list[ProviderPreset]:
    if args.country:
        return providers_for_country(args.country, kind=args.kind)
    if args.kind:
        return providers_of_kind(args.kind)
    return [PROVIDER_PRESETS[key] for key in available_providers()]


def _print_json(data: Any) -> int:
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return EXIT_OK


def _print_table(presets: list[ProviderPreset]) -> None:
    # Widths from the data, not guessed — one long key used to shear the table.
    key_w = max((len(p.key) for p in presets), default=3) + 1
    print(f"{'KEY':<{key_w}} {'MERCATI':<14} {'CATEGORIA':<20} {'FORMATO':<10} VERIF  "
          f"{'PROVA':<12} {'ACCESSO':<12} NOME")
    for preset in presets:
        mark = "sì" if preset.endpoints_verified else "—"
        print(f"{preset.key:<{key_w}} {','.join(preset.countries)[:13]:<14} {preset.kind:<20} "
              f"{preset.renderer:<10} {mark:<6} {_TEST[preset.sandbox_status]:<12} "
              f"{_ACCESS.get(preset.sandbox_access or '', '—'):<12} {preset.name}")
    print(f"\n{len(presets)} piattaforme. VERIF: endpoint implementati su contratto pubblico e coperti dai "
          "test; altrimenti confermare i path sulla documentazione del tuo account. PROVA: l'ambiente di "
          "prova documentato ('?' = non documentato); fonti e date con --sandbox o --json.")


def _print_sandbox(preset: ProviderPreset) -> None:
    where = " ".join(filter(None, (preset.sandbox_url, preset.sandbox_auth_url)))
    print(f"{preset.key}  [{preset.name}]")
    print(f"    prova:   {_TEST[preset.sandbox_status]}{f'  {where}' if where else ''}")
    if preset.sandbox_access:
        page = f"  {preset.sandbox_signup_url}" if preset.sandbox_signup_url else ""
        print(f"    accesso: {_ACCESS[preset.sandbox_access]}{page}")
    if preset.sandbox_source:
        read = f"  (letta il {preset.sandbox_verified_on})" if preset.sandbox_verified_on else ""
        print(f"    fonte:   {preset.sandbox_source}{read}")
    if preset.sandbox_notes:
        print(f"    note:    {preset.sandbox_notes}")


def _print_setup_guide(key: str, lang: str | None, *, as_json: bool = False) -> int:
    """The human-readable form of :func:`einvoice.onboarding.setup_guide`.

    Printed rather than dumped as JSON because this is the one CLI output meant
    to be *read* — it is the same text a host would put on its settings screen,
    and seeing it here is how you check a new preset before shipping it.
    """
    from .onboarding import setup_guide

    # As ``check-provider`` and the transports built with ``environment=`` work.
    guide = setup_guide(key, lang, named_environment=True)
    if as_json:
        return _print_json(guide)
    labels, sandbox = guide["labels"], guide["sandbox"]
    print(f"{guide['name']}  [{guide['key']}]")
    print(f"{labels['category']}: {guide['kind_label']}")
    print(f"{labels['markets']}: {', '.join(guide['countries'])}")
    print(f"{labels['format']}: {guide['renderer_syntax']}  ({guide['renderer']})")
    print(f"{labels['capabilities']}: {', '.join(c['label'] for c in guide['capabilities'])}")
    print(sandbox["status_label"])
    if guide["verification_label"]:
        print(f"{guide['verification_label']}")
    if guide["docs_url"]:
        print(f"{labels['documentation']}: {guide['docs_url']}")

    # A manual channel collects nothing; an empty "Credentials" heading reads
    # like the list failed to load.
    if guide["credentials"] or sandbox["fields"]:
        print(f"\n{labels['credentials']}")
    for field in [*guide["credentials"], *sandbox["fields"]]:
        secret = " ***" if field.get("secret") else ""
        optional = f" ({field['optional_label']})" if field.get("optional_label") else ""
        print(f"  · {field['key']}{secret} — {field['label']}{optional}")
        if field["hint"]:
            print(f"      {field['hint']}")
        if field.get("placeholder"):
            print(f"      → {field['placeholder']}")

    print(f"\n{labels['steps']}")
    for n, step in enumerate(guide["steps"], 1):
        print(f"  {n}. {step['text']}")

    if guide["caveats"]:
        print(f"\n{labels['caveats']}")
        for caveat in guide["caveats"]:
            print(f"  ! {caveat['text']}")
    if guide["notes"]:
        print(f"\n[{guide['notes_language']}] {guide['notes']}")
    return EXIT_OK


# ── check-provider ─────────────────────────────────────────────────────


def add_check_provider(sub: Any) -> None:
    parser = sub.add_parser(
        "check-provider", help="che cosa farebbe un invio con questa configurazione, senza mandare niente",
        description="Dice in che ambiente andrebbe un documento, verso quali indirizzi, quali credenziali "
                    "mancano e, dove il fornitore documenta una chiamata di sola lettura, se l'accesso "
                    "riesce. Esce con 0 se si può inviare, con 1 altrimenti.",
        epilog="Le credenziali si leggono dal file JSON di --credentials o dalle variabili "
               "EINVOICE_<NOME> (EINVOICE_API_KEY, EINVOICE_USERNAME…): sulla riga di comando le "
               "vedrebbe chiunque elenchi i processi.")
    parser.add_argument("key", help="la piattaforma (vedi `einvoice providers`)")
    parser.add_argument("--environment", choices=[TEST, *(e.value for e in Environment)],
                        help="test: l'ambiente di prova del fornitore se si può garantire, altrimenti il "
                             "simulatore (default: sandbox)")
    parser.add_argument("--credentials", metavar="FILE", help="credenziali in JSON ('-' per stdin)")
    parser.add_argument("--base-url", metavar="URL", help="l'indirizzo del tuo account")
    parser.add_argument("--sandbox-url", metavar="URL", help="l'indirizzo di prova avuto dal fornitore")
    parser.add_argument("--confirm-test-credentials", action="store_true",
                        help="le credenziali sono di prova (dove il fornitore usa un indirizzo solo, o "
                             "la prova sta sull'host della produzione)")
    parser.add_argument("--no-access", action="store_true", help="non apre nessuna connessione")
    parser.add_argument("--json", action="store_true", help="la diagnosi in JSON")
    parser.add_argument("--lang", default="it", choices=available_locales(), help="lingua (default: it)")
    parser.set_defaults(func=cmd_check_provider)


def _credentials(preset: ProviderPreset, source: str | None) -> dict[str, Any]:
    """Dalle variabili ``EINVOICE_<NOME>`` e, sopra, dal file."""
    found = {name: os.environ[variable] for name in preset.credentials
             if os.environ.get(variable := f"EINVOICE_{name.upper()}")}
    if source is None:
        return found
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    where = "stdin" if source == "-" else source
    try:
        given = json.loads(text)
    except ValueError:
        # Il messaggio di json cita il testo che non legge: qui sono segreti.
        given = None
    if not isinstance(given, dict):
        raise ProviderConfigError(f"{where}: le credenziali sono un oggetto JSON, "
                                  'per esempio {"username": "…", "password": "…"}')
    misplaced = sorted(_NOT_CREDENTIALS & set(given))
    if misplaced:
        raise ProviderConfigError(f"{where}: {', '.join(misplaced)} non è una credenziale. L'ambiente si "
                                  "sceglie con --environment.")
    return {**found, **given}


def cmd_check_provider(args: argparse.Namespace) -> int:
    """La diagnosi di :func:`einvoice.transport.check_provider`, da leggere."""
    preset = preset_for(args.key)
    options = _credentials(preset, args.credentials)
    for name, value in (("base_url", args.base_url), ("sandbox_base_url", args.sandbox_url)):
        if value:
            options[name] = value
    if args.confirm_test_credentials:
        options["confirm_test_credentials"] = True
    report = asyncio.run(check_provider(preset.key, environment=args.environment,
                                        access=not args.no_access, **options))
    if args.json:
        _print_json(report.to_dict())
        return EXIT_OK if report.ready else EXIT_INVALID
    print(f"{report.name}  [{report.provider}]  {report.environment}")
    for address in report.addresses:
        print(f"  {address}")
    print()
    for sentence in report.sentences(args.lang):
        print(sentence)
    if report.sandbox_notes:
        print(f"\n[it] {report.sandbox_notes}")
    if report.sandbox_source:
        print(report.sandbox_source)
    return EXIT_OK if report.ready else EXIT_INVALID
