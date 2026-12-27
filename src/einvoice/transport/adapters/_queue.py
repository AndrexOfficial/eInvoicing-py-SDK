"""Una coda di avvisi presso il fornitore: esiti degli invii e documenti ricevuti insieme.

Un avviso resta finché chi integra non lo toglie, con ``confirm_received``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = ["QueuedNotice"]


@dataclass(frozen=True)
class QueuedNotice:
    """Un avviso in coda."""

    #: Da dare a ``confirm_received``, che lo toglie dalla coda.
    provider_id: str
    #: Da dare a ``parse_notification`` (l'esito di un invio) o a ``parse_received`` (una fattura).
    payload: dict[str, Any] = field(repr=False)
