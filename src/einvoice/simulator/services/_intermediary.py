"""Ciò che hanno in comune gli intermediari italiani simulati: di quale azienda è una fattura
arrivata, e come si leggono i parametri di una richiesta.

Le fatture d'esempio sono intestate all'azienda di chi prova; un file fatto arrivare è di chi
c'è scritto come cessionario.
"""
from __future__ import annotations

import base64
from datetime import datetime
from typing import TYPE_CHECKING, ClassVar

from ..arrivals import SimulatedArrival
from ..model import SimRequest
from ..network import SimulatedNetwork
from .base import Settings
from .hub import HubService
from .hub_inbox import HubInbox, _Wrong

if TYPE_CHECKING:
    from ...models import Party

__all__ = ["IntermediaryInbox", "IntermediaryService", "buyer_of", "encoded", "moment_in", "seller_of", "whole"]


class IntermediaryInbox(HubInbox):
    """Le fatture ricevute di un intermediario."""

    def _arrived(self) -> list[SimulatedArrival]:
        """Quelle arrivate fin qui, dalla più vecchia."""
        return self.arrivals.all() if self.arrivals else []


class IntermediaryService(HubService):
    """Un hub che per le fatture ricevute, le prove e le risposte ha la forma del suo fornitore."""

    #: Chi risponde per loro.
    inbox_class: ClassVar[type[IntermediaryInbox]] = IntermediaryInbox

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        if not any(settings.extra.get(knob) for knob in ("inbox", "evidence", "responses")):
            self.inbox = self.inbox_class(self)  # chi porta una forma sua la ritrova com'è


def _tax_ids(party: Party | None) -> tuple[str, str]:
    vat = "".join((party.vat_number or "").split()).upper() if party else ""
    return vat.removeprefix("IT"), (party.tax_code or "").upper() if party else ""


def buyer_of(arrival: SimulatedArrival) -> tuple[str, str]:
    """Partita IVA (senza prefisso) e codice fiscale di chi ha ricevuto; vuoti se mancano."""
    return _tax_ids(arrival.invoice.buyer if arrival.invoice else None)


def seller_of(arrival: SimulatedArrival) -> tuple[str, str]:
    """Partita IVA (senza prefisso) e codice fiscale di chi ha emesso."""
    return _tax_ids(arrival.invoice.seller if arrival.invoice else None)


def encoded(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


def whole(request: SimRequest, name: str, usual: int, *, least: int = 1, most: int = 1_000_000) -> int:
    """Un parametro numerico. :raises _Wrong: è altro, o è fuori dai limiti."""
    written = request.query.get(name, str(usual))
    if not written.isdigit() or not least <= int(written) <= most:
        raise _Wrong(400, f"{name}: un numero da {least} a {most}")
    return int(written)


def moment_in(request: SimRequest, name: str, *written: str) -> datetime | None:
    """Un parametro che dice quando, in una delle forme ``written`` di ``strptime``; ``None``
    se non c'è. :raises _Wrong: è scritto in un altro modo."""
    text = request.query.get(name)
    if text is None:
        return None
    for form in written:
        try:
            return datetime.strptime(text, form)
        except ValueError:
            continue
    raise _Wrong(400, f"{name}: la data non si legge")
