"""``python -m einvoice.simulator``: un fornitore simulato su questa macchina.

    python -m einvoice.simulator --provider aruba --port 8080
    python -m einvoice.simulator --provider ksef --scenario timeout_after --scenario auto
    python -m einvoice.simulator --list
    python -m einvoice.simulator --scenarios

È lo stesso comando di ``python -m einvoice simulator``. Codici d'uscita: ``0`` se
lo si ferma (``Ctrl+C`` o ``SIGTERM``), ``1`` se non può partire, ``2`` per un
argomento sbagliato.
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading
from collections.abc import Sequence
from typing import Any

from ..errors import EInvoiceError, ProviderConfigError
from ..transport.presets import PROVIDER_PRESETS
from .ids import IdSource
from .scenarios import FAULTS, MODIFIERS, OUTCOMES
from .server import CONTROL, SimulatorServer
from .wire import simulated_providers

__all__ = ["add_arguments", "run", "main"]

_PORT = 8080


def _port(text: str) -> int:
    if not text.isdecimal() or int(text) > 65535:
        raise argparse.ArgumentTypeError(f"{text!r} non è una porta (da 0 a 65535)")
    return int(text)


def _seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = -1.0
    if not 0 <= value < 3600:
        raise argparse.ArgumentTypeError(f"{text!r} non è un numero di secondi")
    return value


def _credential(text: str) -> tuple[str, str]:
    name, equals, value = text.partition("=")
    if not name or not equals or not value:
        raise argparse.ArgumentTypeError(f"{name or text!r}: serve NOME=VALORE")
    return name, value


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Le opzioni del comando, su un parser proprio o su un sottocomando."""
    parser.add_argument("--provider", metavar="CHIAVE", help="il fornitore da simulare (vedi --list)")
    parser.add_argument("--host", default="127.0.0.1", help="indirizzo su cui ascoltare (default: %(default)s)")
    parser.add_argument("--port", type=_port, default=_PORT,
                        help="porta (default: %(default)s; 0 ne prende una libera)")
    parser.add_argument("--allow-remote", action="store_true",
                        help="permette un --host che altre macchine possono raggiungere")
    parser.add_argument("--scenario", action="append", metavar="NOME",
                        help="cosa succede agli invii (vedi --scenarios). Una volta: vale per tutti; "
                             "ripetuto: uno per invio, nell'ordine")
    parser.add_argument("--step", default=None, metavar="SECONDI",
                        help="distanza fra i passi della rete, o 'nominal' per i tempi veri "
                             "(default: tutto subito)")
    parser.add_argument("--credential", action="append", type=_credential, metavar="NOME=VALORE",
                        help="una credenziale che il simulatore pretende uguale (es. api_key=prova). "
                             "Mai una vera: qui si vede")
    parser.add_argument("--provider-limits", action="store_true",
                        help="applica i limiti di frequenza documentati dal fornitore")
    parser.add_argument("--hang", type=_seconds, default=0.0, metavar="SECONDI",
                        help="attesa prima di chiudere una connessione senza risposta (default: 0)")
    parser.add_argument("--seed", metavar="TESTO", help="identificativi ripetibili a parità di testo")
    parser.add_argument("--log", metavar="FILE",
                        help="alla fine salva qui il registro, senza credenziali né dati personali")
    parser.add_argument("--list", action="store_true", help="elenca i fornitori e la forma che li simula")
    parser.add_argument("--scenarios", action="store_true", help="elenca gli scenari")
    return parser


def _note(key: str, shape: str) -> str:
    preset = PROVIDER_PRESETS.get(key)
    if preset is not None and preset.missing_adapter:
        return "forma generica: il pacchetto non parla ancora la sua"
    return {"pec": "posta, solo in Python", "file": "consegna a mano, solo in Python"}.get(shape, "")


def _print_providers() -> None:
    for key, shape in simulated_providers().items():
        print(f"{key:<24} {shape:<15} {_note(key, shape)}".rstrip())


def _print_scenarios() -> None:
    for title, known in (
            ("Esiti fiscali", OUTCOMES),
            ("Guasti del canale: nome[:argomento][*volte][@operazione]",
             {name: kind.description for name, kind in FAULTS.items()}),
            ("Modificatori", MODIFIERS)):
        print(f"{title}\n" + "\n".join(f"  {name:<18} {text}" for name, text in known.items()) + "\n")
    print("Si uniscono con «+»: rate_limited:2@status+rejected:00404")


def _server(args: argparse.Namespace) -> SimulatorServer:
    given: list[str] = args.scenario or ["auto"]
    options: dict[str, Any] = {"ids": IdSource(args.seed)} if args.seed else {}
    try:
        return SimulatorServer(
            args.provider, host=args.host, port=args.port, allow_remote=args.allow_remote, hang=args.hang,
            scenario=given[0] if len(given) == 1 else given, step=args.step,
            credentials=dict(args.credential or ()), provider_limits=args.provider_limits, **options)
    except OSError as exc:
        raise ProviderConfigError(
            f"Impossibile ascoltare su {args.host}:{args.port}: {exc.strerror or exc}") from None


def _interrupt(_signal: int, _frame: object) -> None:
    raise KeyboardInterrupt


def run(args: argparse.Namespace) -> int:
    """Esegue il comando con gli argomenti già letti."""
    if args.list:
        _print_providers()
        return 0
    if args.scenarios:
        _print_scenarios()
        return 0
    if not args.provider:
        print("errore: serve --provider (--list per l'elenco)", file=sys.stderr)
        return 2
    server = _server(args)
    if threading.current_thread() is threading.main_thread():
        # Chi lo avvia da un altro programma lo ferma così: il registro si salva lo stesso.
        signal.signal(signal.SIGTERM, _interrupt)
    print(f"{args.provider} simulato su {server.url}\nComandi: {server.url}{CONTROL}/\n"
          "Ctrl+C per fermarlo", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        exchanges = server.wire.log.exchanges  # ne tiene mille: il conto è nell'ultimo
        print(f"Fermato. Richieste ricevute: {exchanges[-1].number if exchanges else 0}")
    if args.log:
        print(f"Registro in {server.wire.log.save(args.log)}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = add_arguments(argparse.ArgumentParser(
        prog="python -m einvoice.simulator",
        description="Un fornitore di fatturazione elettronica simulato su questa macchina."))
    try:
        return run(parser.parse_args(argv))
    except EInvoiceError as exc:
        print(f"errore: {exc}", file=sys.stderr)
        return 1
