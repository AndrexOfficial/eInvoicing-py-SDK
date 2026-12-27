"""Ciò che vale per le prove di ogni adattatore: gli strumenti delle altre prove, nessuna
attesa, nessun token rimasto da una prova di prima."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# ``wire_tools`` e ``official_pages`` servono anche lanciando solo questa cartella.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from einvoice.transport import _http
from einvoice.transport._tokens import forget_tokens


@pytest.fixture(autouse=True)
def fresh_tokens():
    forget_tokens()


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Le pause fra un tentativo e l'altro si contano, non si fanno."""
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(_http, "_sleep", pause)
    return pauses
