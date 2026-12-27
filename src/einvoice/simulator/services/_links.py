"""Gli indirizzi che aprono un file per un po', senza credenziali.

Chi ne tiene uno vecchio, o lo cambia, non apre niente: come presso i fornitori che danno i file
così (Pennylane, Saphety).
"""
from __future__ import annotations

import hashlib
from datetime import timedelta
from typing import TYPE_CHECKING

from ...transport._address import SIMULATOR_DOMAIN
from ..model import SimRequest

if TYPE_CHECKING:
    from ..network import SimulatedNetwork

__all__ = ["SignedLinks", "origin_of"]


def origin_of(request: SimRequest) -> str:
    """L'inizio di un indirizzo sullo stesso servizio; in chiaro solo dietro una porta locale."""
    here = request.host or request.header("Host")
    return f"https://{here}" if here.endswith(SIMULATOR_DOMAIN) else f"http://{here}"


class SignedLinks:
    """I segni che stanno in quegli indirizzi: di che cosa, fino a quando, e la firma."""

    def __init__(self, network: SimulatedNetwork, life: timedelta) -> None:
        self._network, self._life = network, life

    def mark(self, what: str) -> str:
        return self._written(what, str(int((self._network.now() + self._life).timestamp())))

    def _written(self, what: str, until: str) -> str:
        return f"{what}~{until}~{hashlib.sha256(f'{id(self)}:{what}:{until}'.encode()).hexdigest()}"

    def read(self, mark: str) -> str:
        """Di che cosa parla un segno; vuoto se è scaduto o non è uno dei nostri."""
        what, until = ([*mark.rsplit("~", 2), "", ""])[:2]
        good = until.isdigit() and self._written(what, until) == mark
        return what if good and int(until) >= self._network.now().timestamp() else ""
