"""Il simulatore dei fornitori: lo stesso codice della produzione, senza uscire
dalla macchina.

    transport = transport_for_provider("aruba", environment="simulator", scenario="timeout_after")

È l'adattatore vero: scrive le stesse richieste, legge le stesse risposte e
solleva gli stessi errori. Cambia solo chi risponde. L'esito fiscale lo decide
:mod:`einvoice.mock` con le regole di ogni paese; davanti c'è la forma di ogni
fornitore (:mod:`einvoice.simulator.services`) e i guasti che si chiedono per
nome (:mod:`einvoice.simulator.scenarios`).

Per comandarlo e guardare cosa è passato si tiene il filo:

    wire = simulated_wire("aruba", scenario=["timeout_after", "auto"])
    transport = transport_for_provider("aruba", wire=wire)
    ...
    wire.log.save("scambi.json")       # senza credenziali né dati personali
    wire.webhooks()                    # le notifiche, da dare a parse_notification

Chi scrive in un altro linguaggio lo avvia come servizio locale:

    python -m einvoice.simulator --provider aruba --port 8080

Ogni identificativo è riconoscibile (:func:`is_simulated_id`) e i risultati
portano ``environment="simulator"``. Cosa prova e cosa non prova: ``docs/SIMULATOR.md``.
"""
from __future__ import annotations

from .arrivals import SimulatedArrival
from .ids import IdSource, is_simulated_id
from .recorder import Difference, Exchange, ExchangeLog
from .recorder import compare as compare_logs
from .recorder import load as load_log
from .scenarios import FAULTS, MODIFIERS, OUTCOMES, SCENARIOS
from .services import Webhook
from .signing import webhook_public_key
from .wire import SimulatedWire, simulated_providers, simulated_scenarios, simulated_wire, simulator_of

__all__ = [
    "FAULTS",
    "MODIFIERS",
    "OUTCOMES",
    "SCENARIOS",
    "Difference",
    "Exchange",
    "ExchangeLog",
    "IdSource",
    "SimulatedArrival",
    "SimulatedWire",
    "Webhook",
    "compare_logs",
    "is_simulated_id",
    "load_log",
    "simulated_providers",
    "simulated_scenarios",
    "simulated_wire",
    "simulator_of",
    "webhook_public_key",
]
