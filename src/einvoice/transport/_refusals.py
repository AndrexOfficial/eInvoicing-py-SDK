"""Perché una prova non parte, detto a chi la chiede: il motivo, la pagina dove è
scritto, le strade che restano."""
from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ..errors import SandboxUnavailable

if TYPE_CHECKING:
    from .presets.model import ProviderPreset

__all__ = ["cited", "sandbox_refusal", "unavailable"]

_WAYS_OUT = "Strade: environment='simulator' (niente esce dalla macchina)"
_DECLARE = "; sandbox_base_url='https://…' se il fornitore vi ha dato un indirizzo di prova"
_LIVE = "; environment='production' per un documento vero"

_WHY = {
    "none": "non ha un ambiente di prova",
    "unknown": "non documenta pubblicamente un ambiente di prova",
    "private": "ha un ambiente di prova a un indirizzo che consegna con l'account o l'accreditamento",
}


def cited(preset: ProviderPreset | None) -> str:
    """La pagina dove è scritto, fra parentesi, col giorno in cui è stata letta."""
    if preset is None or not preset.sandbox_source:
        return ""
    read = f", letta il {preset.sandbox_verified_on}" if preset.sandbox_verified_on else ""
    return f" ({preset.sandbox_source}{read})"


def unavailable(name: str, preset: ProviderPreset | None, why: str, *,
                declare: bool = True, live: bool = True) -> SandboxUnavailable:
    """L'errore, con le strade che in quel caso hanno senso."""
    return SandboxUnavailable(
        f"{name}: {why} {_WAYS_OUT}{_DECLARE if declare else ''}{_LIVE if live else ''}.",
        provider=preset.key if preset else name,
        sandbox_status=preset.sandbox_status if preset else "unknown",
        source=(preset.sandbox_source or None) if preset else None)


def sandbox_refusal(name: str, preset: ProviderPreset | None, *, declared: str | None = None,
                    reachable: bool = True, extra: Mapping[str, Any] | None = None) -> SandboxUnavailable | None:
    """Perché questo fornitore non può essere provato così, o ``None``.

    ``declared`` è l'indirizzo di prova dichiarato da chi chiama; ``reachable``
    è falso per un canale che non ne può avere uno (la PEC); ``extra`` è quello
    di chi chiama: dove il pacchetto non sa inviare, un indirizzo non basta.
    """
    status = preset.sandbox_status if preset else "unknown"
    if reachable and (declared or status in ("public", "credentials")):
        return None
    reason = f"{_WHY[status if status in _WHY else 'none']}{cited(preset)}."
    gap = preset.contract_gap(extra or {}) if preset else ""
    if gap:
        return unavailable(name, preset, f"{reason} Un indirizzo non basterebbe: {gap}.",
                           declare=False, live=False)
    return unavailable(name, preset, f"{reason} Il documento sarebbe vero, quindi il trasporto "
                       "non parte.", declare=reachable)
