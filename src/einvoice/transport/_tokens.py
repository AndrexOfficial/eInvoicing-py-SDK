"""I token di accesso, condivisi fra i trasporti di uno stesso processo.

Chi integra costruisce un trasporto a ogni richiesta, e i fornitori limitano gli
accessi: Aruba ne ammette uno al minuto per indirizzo IP. Con un token per
trasporto il secondo invio nello stesso minuto riceveva un 429.

I token stanno solo in memoria, separati per filo (il simulatore non vede quelli
veri) e per credenziale: la chiave è un'impronta, la password non si conserva.
Chi cambia password cambia chiave, quindi rifà l'accesso.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

__all__ = ["AccessToken", "TokenShelf", "forget_tokens"]


@dataclass
class AccessToken:
    """Un token col suo termine, misurato su un orologio che non torna indietro."""

    value: str
    expires_at: float
    refresh: str | None = None
    refresh_until: float = 0.0

    @property
    def usable(self) -> bool:
        return time.monotonic() < self.expires_at

    @property
    def refreshable(self) -> bool:
        return bool(self.refresh) and time.monotonic() < self.refresh_until


_shelves: WeakKeyDictionary[Any, dict[str, AccessToken]] = WeakKeyDictionary()
_locks: WeakKeyDictionary[Any, dict[str, asyncio.Lock]] = WeakKeyDictionary()


def forget_tokens() -> None:
    """Dimentica ogni token: il prossimo invio rifà l'accesso."""
    _shelves.clear()


class TokenShelf:
    """Il posto del token di una credenziale."""

    def __init__(self, wire: Any, *credential: object):
        text = "\x00".join(str(part) for part in credential)
        self._key = hashlib.sha256(text.encode("utf-8")).hexdigest()
        try:
            self._tokens = _shelves.setdefault(wire, {})
        except TypeError:  # un filo che non ammette riferimenti deboli: token suoi
            self._tokens = {}

    @property
    def token(self) -> AccessToken | None:
        return self._tokens.get(self._key)

    @token.setter
    def token(self, token: AccessToken | None) -> None:
        if token is None:
            self._tokens.pop(self._key, None)
        else:
            self._tokens[self._key] = token

    def lock(self) -> asyncio.Lock:
        """Un accesso alla volta: due invii insieme aspettano lo stesso token.

        Un lucchetto per ciclo di eventi, perché ``asyncio`` non li condivide.
        """
        return _locks.setdefault(asyncio.get_running_loop(), {}).setdefault(self._key, asyncio.Lock())
