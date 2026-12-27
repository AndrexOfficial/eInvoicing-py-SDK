"""Stampanti fiscali e registratori di cassa telematici, comandati dal gestionale.

Il pacchetto scrive i comandi nella lingua di ogni marca, ne legge le risposte e dice com'è
finita. A portare avanti e indietro pensa chi lo usa: il server se è nella rete del negozio,
un programma sul computer della cassa, la pagina aperta nel browser, l'app sul telefono::

    from einvoice.registers import (
        Maker, Operation, RegisterJob, RegisterSale, SaleLine, SimulatedRegister, Tender)

    register = SimulatedRegister(Maker.EPSON)
    sale = RegisterSale(lines=[SaleLine.of("Caffè", "1.20", 2, vat_rate=10)],
                        tenders=[Tender("card", "2.40")])
    outcome = RegisterJob(register.settings, Operation.sell(sale)).run_sync(register.answer)
    outcome.document.reference              # «0001-0001»

Un comando ha **tre** esiti: fatto, non fatto e *non si sa*. Con il terzo non si ristampa:
si chiede al registratore com'è finita (:meth:`Operation.settle`).

Marche: Epson, RCH e Custom. Che cosa di ognuna viene dai manuali del costruttore, e che cosa
va provato con il tecnico, sta in ``docs/REGISTERS.md``.
"""
from __future__ import annotations

from .exchange import Failure, RegisterAnswer, RegisterRequest, carry
from .families import RegisterFamily, family_of
from .job import Carrier, RegisterJob, factory_settings, hello_to, identify, recognises, supported
from .model import Maker, OriginalReceipt, RegisterSale, RegisterSettings, SaleLine, Tender
from .operations import Operation, OperationKind
from .outcome import (
    ClosureResult,
    IssuedDocument,
    Mark,
    Outcome,
    OutcomeState,
    Paper,
    RegisterDepartment,
    RegisterPayment,
    RegisterStatus,
)
from .problems import Problem
from .simulator import RegisterFault, SimulatedRegister

__all__ = [
    # Che cosa si batte, e su quale apparecchio
    "Maker", "OriginalReceipt", "RegisterSale", "RegisterSettings", "SaleLine", "Tender", "factory_settings",
    # Che cosa si chiede
    "Operation", "OperationKind", "RegisterJob", "supported",
    # Com'è andata
    "ClosureResult", "IssuedDocument", "Mark", "Outcome", "OutcomeState", "Paper", "Problem",
    "RegisterDepartment", "RegisterPayment", "RegisterStatus",
    # Chi porta avanti e indietro
    "Carrier", "Failure", "RegisterAnswer", "RegisterRequest", "carry",
    # Che apparecchio c'è
    "RegisterFamily", "family_of", "hello_to", "identify", "recognises",
    # Provare senza un apparecchio
    "RegisterFault", "SimulatedRegister",
]
