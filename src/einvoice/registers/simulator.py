"""Un registratore che non esiste, per provare senza carta e senza Agenzia delle Entrate.

Risponde nella lingua della marca scelta, tiene la giornata, il giornale e il cassetto, e
rifiuta ciò che un apparecchio rifiuterebbe. Il gestionale gli manda le stesse richieste
che manderebbe a uno vero::

    register = SimulatedRegister(Maker.EPSON)
    job = RegisterJob(RegisterSettings(Maker.EPSON), Operation.sell(sale))
    outcome = job.run_sync(register.answer)
    register.till.printed                   # lo scontrino, riga per riga

I guasti si mettono in coda con :meth:`SimulatedRegister.fail`: la risposta che si perde
dopo che lo scontrino è uscito è quella da provare per prima.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from enum import Enum
from types import ModuleType
from typing import Any

from .._clock import european_clock
from .._fields import Fields, member
from . import _simulated_custom, _simulated_epson, _simulated_rch
from ._simulated_till import Till
from .exchange import RegisterAnswer, RegisterRequest
from .model import Maker, RegisterSettings
from .outcome import RegisterDepartment

__all__ = ["RegisterFault", "SimulatedRegister"]

_LANGUAGES: dict[Maker, ModuleType] = {
    Maker.EPSON: _simulated_epson, Maker.RCH: _simulated_rch, Maker.CUSTOM: _simulated_custom}


class RegisterFault(str, Enum):
    """Che cosa può andare storto fra il gestionale e il registratore."""

    #: Spento, o fuori dalla rete: la richiesta non parte nemmeno.
    UNREACHABLE = "unreachable"
    #: La connessione cade prima che il registratore riceva il comando.
    LOST_BEFORE = "lost_before"
    #: Il comando è stato eseguito, e la risposta si perde.
    LOST_AFTER = "lost_after"
    #: Eseguito, ma torna una risposta che non si legge.
    UNREADABLE = "unreadable"
    #: Sta facendo altro.
    BUSY = "busy"
    #: La carta finisce a metà del documento.
    PAPER_HALFWAY = "paper_halfway"
    #: Chi porta la rimanda da solo: eseguita due volte, torna la risposta della seconda.
    RESENT = "resent"

    @property
    def only_when_acting(self) -> bool:
        """I guasti che hanno senso solo su un comando che stampa, non su una lettura."""
        return self not in (RegisterFault.UNREACHABLE, RegisterFault.BUSY)


class SimulatedRegister:
    """Un registratore simulato, con la memoria di uno vero.

    ``till`` si può leggere e cambiare: finire la carta (``till.paper = "out"``), aprire il
    coperchio, metterlo in prova o fuori servizio. ``void_needs_lines`` vale per Custom: fa
    come una K3-N RT, che a un annullo senza righe risponde di sì e non stampa niente.
    """

    def __init__(self, maker: Maker | str, *, serial: str = "", training: bool = False,
                 void_needs_lines: bool = False) -> None:
        self.maker: Maker = member(Maker, maker, "Marca del registratore")
        usual, departments = _LANGUAGES[self.maker].SETUP
        self.till = Till(serial or usual, dict(departments), training=training,
                         cancelling_uses_a_number=self.maker is Maker.EPSON,
                         memo={"void_needs_lines": True} if void_needs_lines else {})
        #: I guasti in attesa, nell'ordine in cui capiteranno.
        self.faults: list[RegisterFault] = []

    @property
    def settings(self) -> RegisterSettings:
        """Le impostazioni che un tecnico scriverebbe per questo apparecchio."""
        return RegisterSettings(self.maker, serial=self.till.serial, training=self.till.training,
                                departments=[_department(index, vat)
                                             for index, vat in self.till.departments.items()])

    def fail(self, *faults: RegisterFault | str) -> None:
        """Mette in coda dei guasti: ognuno capita una volta, al primo comando adatto."""
        self.faults += [member(RegisterFault, one, "Guasto") for one in faults]

    def answer(self, request: RegisterRequest, now: datetime | None = None) -> RegisterAnswer:
        """Esegue una richiesta. ``now`` è l'ora dell'apparecchio; senza, quella italiana di adesso."""
        when = now or datetime.now(UTC)
        self.till.now = when if when.tzinfo is None else european_clock(when, 1).replace(tzinfo=None)
        language = _LANGUAGES[self.maker]
        if request.path.partition("?")[0] != language.PATH:
            return RegisterAnswer(404, "Not Found")
        fault = self._due(request)
        if fault is RegisterFault.UNREACHABLE:
            return RegisterAnswer.not_sent("simulated")
        if fault is RegisterFault.LOST_BEFORE:
            return RegisterAnswer.lost("simulated")
        if fault is RegisterFault.BUSY:
            return RegisterAnswer(200, language.busy(self.till))
        if fault is RegisterFault.RESENT:
            language.answer(self.till, request.body)
        body = language.answer(self.till, request.body, stop_halfway=fault is RegisterFault.PAPER_HALFWAY)
        if fault is RegisterFault.LOST_AFTER:
            return RegisterAnswer.lost("simulated")
        return RegisterAnswer(200, "<html>" if fault is RegisterFault.UNREADABLE else body)

    def _due(self, request: RegisterRequest) -> RegisterFault | None:
        if not self.faults or (self.faults[0].only_when_acting and not request.acts):
            return None
        return self.faults.pop(0)

    async def carry(self, request: RegisterRequest) -> RegisterAnswer:
        """Come :func:`~.exchange.carry`, per :meth:`RegisterJob.run`."""
        return self.answer(request)

    # ── salvare ────────────────────────────────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        """Tutta la memoria, per ritrovare domani la giornata di oggi."""
        return {"maker": self.maker.value, "till": self.till.to_dict(),
                "faults": [one.value for one in self.faults]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SimulatedRegister:
        read = Fields(data, "registratore simulato", root=True)
        register = cls(read.required_choice(Maker, "maker"))
        register.till = Till.from_dict(data["till"])
        register.fail(*_known(read.texts("faults")))
        return register


def _known(faults: Iterable[str]) -> list[RegisterFault]:
    return [RegisterFault(one) for one in faults]


def _department(index: str, vat: str) -> RegisterDepartment:
    nature = None if vat.isdigit() else vat
    return RegisterDepartment.from_dict(
        {"index": int(index), "description": f"IVA {vat}%" if nature is None else vat,
         "rate": vat if nature is None else "0", "nature": nature})
