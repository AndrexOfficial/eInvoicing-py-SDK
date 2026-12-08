"""I moduli di vendita e rimborso sono raggiungibili dalla radice del pacchetto.

Nei due versi, come la guardia di ``test_pos``: ogni nome pubblico dei moduli
nuovi sta in ``einvoice.__all__``, e ogni nome esportato esiste.
"""
from __future__ import annotations

import importlib

import pytest

import einvoice

MODULES = ("vouchers", "deposits", "bills", "subscriptions", "documents", "commerce", "pos",
           "receipt", "serde")


@pytest.mark.parametrize("name", MODULES)
def test_every_public_name_is_exported(name):
    module = importlib.import_module(f"einvoice.{name}")
    missing = [n for n in getattr(module, "__all__", []) if n not in einvoice.__all__]
    assert missing == []
    assert [n for n in module.__all__ if not hasattr(module, n)] == []


def test_every_exported_name_exists():
    assert [n for n in einvoice.__all__ if not hasattr(einvoice, n)] == []
