"""Che cosa faceva la 0.12.1, misurato su di lei: serve a ``test_upgrade_from_0_12.py``.

    git worktree add /tmp/v0121 0.12.1
    PYTHONPATH=/tmp/v0121/src python tests/upgrade_tools.py      # riscrive i file in tests/data

Con le sorgenti della 0.12.1 davanti scrive in ``tests/data`` le misure ``*_0.12.1.json``;
``public_api_0.12.1.txt`` è l'uscita di ``scripts/public_api.py`` con lo stesso ``PYTHONPATH``.
Una misura non si rifà con un'altra versione: è il punto fermo del confronto.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import pkgutil
import re
import sys
import warnings
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

import einvoice
from einvoice import (
    Address,
    BankAccount,
    Invoice,
    LineItem,
    Party,
    Payment,
    PaymentMeans,
    available_renderers,
    get_renderer,
    i18n,
    reference,
    setup_guide,
    supported_countries,
)
from einvoice.transport import TransportConfig, available_transports, get_transport, transport_for_provider
from einvoice.transport.providers import PROVIDER_PRESETS

DATA = Path(__file__).resolve().parent / "data"

#: L'indirizzo di un servizio di chi chiama.
OWN = "https://gateway.example.test/api"
ADDRESSES = {"theirs": None, "own": OWN}
CREDENTIALS = {"all": {"api_key": "key", "username": "user", "password": "word", "company_id": "7"},
               "key": {"api_key": "key"}}
#: Canali senza richieste HTTP, o con un protocollo loro: hanno la loro prova.
OTHER_PROTOCOLS = frozenset({
    "agenzia_entrate", "assoinvoice", "face", "file", "file_export", "ksef", "mock", "pec", "sandbox",
    "sdi_pec", "sdicoop", "sdipec", "verifactu", "xml_export"})
_USUAL_HEADERS = frozenset({
    "accept", "accept-encoding", "connection", "content-length", "content-type", "host", "user-agent"})


def sample() -> Invoice:
    seller = Party(name="Trattoria Prova Srl", vat_number="01234567897",
                   address=Address("Via Roma 1", "20100", "Milano", "MI"))
    buyer = Party(name="Cliente Srl", vat_number="09876543217", sdi_code="ABCDEF1",
                  address=Address("Via Po 2", "10100", "Torino", "TO"))
    return Invoice(number="107/FPA", date=date(2026, 12, 26), seller=seller, buyer=buyer,
                   lines=[LineItem("Cena", Decimal(2), Decimal("10.00"), Decimal(22))],
                   payments=[Payment(PaymentMeans.BANK_TRANSFER, account=BankAccount("IT60X0542811101000000123456"))])


# ── le chiamate di un canale ────────────────────────────────────────────────


class Provider:
    """Un fornitore che dice sempre di sì, e ricorda che cosa gli è stato chiesto.

    Risponde lui a ogni client HTTP del processo, finché non si chiama ``patch.undo()``."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.document = get_renderer("fatturapa").render(sample())
        self.seen: list[str] = []
        provider = self

        class Wire(httpx.AsyncBaseTransport):
            def __init__(self, **_: Any) -> None:
                """Al posto di quello vero, che a ogni client rilegge i certificati."""

            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                await request.aread()
                provider.note(request)
                return provider.answer(request)

        patch.setattr("httpx._client.AsyncHTTPTransport", Wire)

    def answer(self, request: httpx.Request) -> httpx.Response:
        route = request.url.path
        if route.endswith("/info/vat_types"):
            return httpx.Response(200, json={"data": [{"id": 0, "value": 22, "is_disabled": False}]})
        if route.endswith("/e_invoice/xml"):
            return httpx.Response(200, content=self.document.content, headers={"Content-Type": "text/xml"})
        return httpx.Response(200, json={
            "access_token": "token", "expires_in": 3600, "token": "token", "id": "42", "uuid": "42",
            "errorCode": "0000", "errorDescription": "", "uploadFileName": "IT01234567897_00001.xml",
            "status": "sent", "data": {"id": 42, "name": "x"}})

    def note(self, request: httpx.Request) -> None:
        """Metodo, indirizzo, credenziali e campi: ciò che il fornitore riconosce."""
        words = [request.method, str(request.url)]
        words += [f"{name}: {value}" for name, value in sorted(request.headers.items())
                  if name not in _USUAL_HEADERS and name != "idempotency-key"]
        kind = request.headers.get("content-type", "").split(";")[0]
        if request.method != "GET" and kind:
            words.append(kind)
            if kind == "application/json":
                words.append("{" + ", ".join(sorted(json.loads(request.content))) + "}")
        self.seen.append(" | ".join(words))

    def ask(self, build: Callable[[], Any], call: Callable[[Any], Any]) -> dict[str, Any]:
        """Le richieste di una chiamata e come è finita."""
        self.seen.clear()
        _forget_tokens()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                outcome = asyncio.run(call(build())).status
            except Exception as exc:
                outcome = type(exc).__name__
        return {"asked": list(self.seen), "outcome": outcome}


def _forget_tokens() -> None:
    """I token che dalla 0.13 i trasporti di un processo si dividono."""
    try:
        tokens = importlib.import_module("einvoice.transport._tokens")
    except ModuleNotFoundError:
        return
    tokens.forget_tokens()


def _builders(name: str, config: dict[str, Any]) -> Iterator[Callable[[], Any]]:
    """I due modi di costruire un canale, come li scrivono i prodotti."""
    preset = PROVIDER_PRESETS.get(name)
    channel = name if preset is None or name in available_transports() else preset.transport
    yield lambda: get_transport(channel, TransportConfig(name=name, timeout=5.0, extra={}, **config))
    if preset is not None:
        yield lambda: transport_for_provider(name, **{k: v for k, v in config.items() if v is not None})


def channels() -> list[str]:
    return sorted((set(available_transports()) | set(PROVIDER_PRESETS)) - OTHER_PROTOCOLS)


def calls(name: str, provider: Provider) -> dict[str, dict[str, Any]]:
    """Che cosa chiede ``name`` per inviare e per leggere uno stato, caso per caso."""
    found = {}
    for sandbox in (True, False):
        for address, url in ADDRESSES.items():
            for which, given in CREDENTIALS.items():
                for way, build in enumerate(_builders(name, {"sandbox": sandbox, "base_url": url, **given})):
                    case = f"sandbox={sandbox} {address} {which} {('config', 'preset')[way]}"
                    found[case] = {
                        "send": provider.ask(build, lambda t: t.transmit(provider.document, sample())),
                        "status": provider.ask(build, lambda t: t.fetch_status("42"))}
    return found


def together(measured: dict[str, dict[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Le stesse misure, scritte una volta per tutti i canali che si comportano uguale."""
    groups: dict[str, dict[str, Any]] = {}
    for channel, cases in measured.items():
        for case, found in cases.items():
            group = groups.setdefault(json.dumps(found, sort_keys=True), {**found, "cases": {}})
            group["cases"].setdefault(case, []).append(channel)
    return [{**group, "cases": _by_channels(group["cases"])} for group in groups.values()]


def _by_channels(cases: dict[str, list[str]]) -> dict[str, list[str]]:
    """``{caso: [canali]}`` → ``{"canale canale…": [casi]}``."""
    shared: dict[str, list[str]] = {}
    for case, names in cases.items():
        shared.setdefault(" ".join(names), []).append(case)
    return shared


def apart(groups: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """Il contrario di :func:`together`."""
    measured: dict[str, dict[str, dict[str, Any]]] = {}
    for group in groups:
        for names, cases in group["cases"].items():
            for name in names.split():
                measured.setdefault(name, {}).update(
                    {case: {"send": group["send"], "status": group["status"]} for case in cases})
    return measured


# ── i nomi importabili ──────────────────────────────────────────────────────


def modules() -> Iterator[ModuleType]:
    yield einvoice
    for info in pkgutil.walk_packages(einvoice.__path__, "einvoice."):
        if not info.name.endswith("__main__"):
            yield importlib.import_module(info.name)


def importable(module: ModuleType) -> list[str]:
    """I nomi senza «_» di un modulo, tolti quelli della libreria standard."""
    names = []
    for name, value in vars(module).items():
        home = (getattr(value, "__module__", None) or "").partition(".")[0]
        borrowed = isinstance(value, ModuleType) or home in sys.stdlib_module_names
        if not (name.startswith("_") or borrowed or re.fullmatch(r"TYPE_CHECKING|UTC|ROUND_\w+|[A-Z]", name)):
            names.append(name)
    return sorted(names)


# ── i dati di riferimento, che un prodotto passa alla sua interfaccia ───────


def shape(value: Any, at: str = "") -> Iterator[tuple[str, str]]:
    """``(percorso, tipo)`` di ogni campo di una risposta in JSON."""
    if isinstance(value, dict):
        yield at, "object"
        for key, child in value.items():
            yield from shape(child, f"{at}.{key}")
    elif isinstance(value, list | tuple):
        yield at, "list"
        for child in value:
            yield from shape(child, f"{at}[]")
    else:
        yield at, "null" if value is None else type(value).__name__


def references() -> dict[str, dict[str, list[str]]]:
    """I campi delle risposte di :mod:`einvoice.reference` e della guida, coi loro tipi."""
    countries, presets = supported_countries(), sorted(PROVIDER_PRESETS)
    asked = {
        "country_reference": [reference.country_reference(code, "it") for code in countries],
        "product_categories": reference.product_categories("it"),
        "reference_metadata": reference.reference_metadata(),
        "provider_reference": [reference.provider_reference(key, "it") for key in presets],
        "provider_kind_reference": reference.provider_kind_reference("it"),
        "all_renderer_references": reference.all_renderer_references("it"),
        "locale_reference": reference.locale_reference(),
        "all_device_references": reference.all_device_references(),
        "pos_payment_reference": reference.pos_payment_reference(),
        "fiscal_device_catalogue": reference.fiscal_device_catalogue(),
        "pos_terminal_catalogue": reference.pos_terminal_catalogue(),
        "integrable_devices": [reference.integrable_devices(code) for code in (None, *countries)],
        "setup_guide": [setup_guide(key, "it") for key in presets]}
    found: dict[str, dict[str, list[str]]] = {}
    for name, answer in asked.items():
        fields: dict[str, set[str]] = {}
        for path, kind in shape(answer):
            fields.setdefault(path, set()).add(kind)
        found[name] = {path: sorted(kinds) for path, kinds in sorted(fields.items())}
    return found


def vocabulary() -> dict[str, list[str]]:
    """Le parole con cui si chiede una cosa: canali, formati, fornitori, lingue, testi."""
    return {"transports": available_transports(), "renderers": available_renderers(),
            "presets": sorted(PROVIDER_PRESETS), "languages": sorted(i18n.LOCALES),
            "countries": sorted(supported_countries()), "texts": i18n.translation_keys()}


def main() -> None:
    if einvoice.__version__ != "0.12.1":
        raise SystemExit(f"la misura è della 0.12.1, e queste sono le sorgenti della {einvoice.__version__}")
    with pytest.MonkeyPatch.context() as patch:
        provider = Provider(patch)
        found = {name: calls(name, provider) for name in channels()}
    groups = together(found)
    assert apart(groups) == found
    measured = {"calls": groups, "names": {module.__name__: " ".join(importable(module)) for module in modules()},
                "references": references(), "vocabulary": vocabulary()}
    for what, value in measured.items():
        target = DATA / f"{what}_0.12.1.json"
        target.write_text(json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"scritto {target.name}: {target.stat().st_size} byte")


if __name__ == "__main__":
    main()
