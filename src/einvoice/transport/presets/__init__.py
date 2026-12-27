"""I preset, un file per categoria: qui si riuniscono in una tabella sola.

Si importano da :mod:`einvoice.transport.providers`, che è la porta pubblica.
"""
from __future__ import annotations

from . import compliance, italy, networks, platforms, portals
from .model import ProviderPreset

__all__ = ["PROVIDER_PRESETS"]

_GROUPS = (italy, networks, platforms, compliance, portals)

PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    key: preset for group in _GROUPS for key, preset in group.PRESETS.items()
}

if len(PROVIDER_PRESETS) != sum(len(group.PRESETS) for group in _GROUPS):
    raise RuntimeError("due preset con la stessa chiave in file diversi")
