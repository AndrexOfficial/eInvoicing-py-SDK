"""Attrezzi delle prove sui registratori: una vendita, un giro completo, un guasto a un passo preciso."""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, datetime

from einvoice.registers import (
    Maker,
    Operation,
    OriginalReceipt,
    Outcome,
    RegisterAnswer,
    RegisterJob,
    RegisterRequest,
    RegisterSale,
    RegisterSettings,
    SaleLine,
    SimulatedRegister,
    Tender,
)

NOW = datetime(2027, 1, 11, 10, 25)
TODAY = date(2027, 1, 11)
MAKERS = tuple(Maker)

Tamper = Callable[[SimulatedRegister, RegisterRequest], RegisterAnswer]


def dinner(**more: object) -> RegisterSale:
    """Tre righe con tre aliquote, uno sconto di riga, e due pagamenti con il resto."""
    usual: dict[str, object] = {
        "lines": [SaleLine.of("Caffè", "1.20", 2, vat_rate=10),
                  SaleLine.of("Vino rosso", "18.00", vat_rate=22, discount="1.00"),
                  SaleLine.of("Lezione", "5.00", vat_rate=0, nature="N4")],
        "tenders": [Tender("card", "10.00"), Tender("cash", "20.00")]}
    return RegisterSale(**{**usual, **more})  # type: ignore[arg-type]


def one_line(price: str = "10.00", method: str = "card", **more: object) -> RegisterSale:
    return RegisterSale(lines=[SaleLine.of("Cena", price, vat_rate=10)],
                        tenders=[Tender(method, price)], **more)  # type: ignore[arg-type]


class Counter:
    """Chi porta, e tiene nota di che cosa ha portato."""

    def __init__(self, register: SimulatedRegister, *, now: datetime = NOW, resends: bool = False) -> None:
        self.register, self.now, self.resends = register, now, resends
        self.requests: list[RegisterRequest] = []
        #: Che cosa fare al posto di una consegna normale, per numero di richiesta.
        self.tampers: dict[int, Tamper] = {}

    def __call__(self, request: RegisterRequest) -> RegisterAnswer:
        self.requests.append(request)
        tamper = self.tampers.get(len(self.requests) - 1)
        if tamper is not None:
            return tamper(self.register, request)
        return self.register.answer(request, self.now)

    def run(self, operation: Operation, settings: RegisterSettings | None = None) -> Outcome:
        """L'operazione fino in fondo. L'esito deve sopravvivere a un giro in JSON."""
        settings = settings or self.register.settings
        job = RegisterJob(settings, operation, at=self.now, resends=self.resends)
        outcome = job.run_sync(self, sleep=lambda seconds: None)
        assert Outcome.from_dict(json.loads(json.dumps(outcome.to_dict()))) == outcome
        again = RegisterJob.from_dict(json.loads(json.dumps(job.to_dict())), settings)
        assert again.outcome == outcome
        return outcome

    @property
    def steps(self) -> list[str]:
        return [request.step for request in self.requests]


def till(maker: Maker | str, *, resends: bool = False, **more: object) -> Counter:
    return Counter(SimulatedRegister(maker, **more), resends=resends)  # type: ignore[arg-type]


def issued(outcome: Outcome) -> OriginalReceipt:
    """Lo scontrino appena uscito, come lo si cita in un annullo o in un reso."""
    assert outcome.document is not None and outcome.document.closure and outcome.document.number
    return OriginalReceipt(outcome.document.closure, outcome.document.number, TODAY)
