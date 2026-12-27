"""``docs/TROUBLESHOOTING.md`` cita messaggi e codici: devono essere quelli del pacchetto."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

import pytest

import einvoice
from einvoice import (
    Address,
    Invoice,
    LineItem,
    Party,
    ProForma,
    describe_sdi_error,
    errors,
    get_renderer,
    parse_invoice,
    pdf,
    transport_for_provider,
)
from wire_tools import ScriptedWire, ok, sale

PAGE = (Path(__file__).resolve().parent.parent / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
HOME = Address("Via Roma 1", "00184", "Roma", "RM")
SELLER = Party(name="Alfa S.r.l.", vat_number="01234567897", address=HOME)
BUYER = Party(name="Beta S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG", address=HOME)


def _validate(**changes: object) -> None:
    fields = {"number": "1", "date": date(2026, 12, 1), "seller": SELLER, "buyer": BUYER,
              "lines": [LineItem("Servizio", 1, "10", 22)], **changes}
    Invoice(**fields).validate()  # type: ignore[arg-type]


def _buyer(**changes: object) -> Party:
    return Party(**{"name": "Beta", "vat_number": "09876543217", "address": HOME, **changes})  # type: ignore[arg-type]


def _send(environment: str, key: str = "aruba", **options: str) -> None:
    transport_for_provider(key, environment=environment, **options)


def _transmit_without_an_identifier() -> None:
    account = {"username": "u", "password": "p", "app_key": "k"}
    transport = transport_for_provider("ecosio", environment="sandbox", wire=ScriptedWire(ok({"taken": True})),
                                       **account)
    asyncio.run(transport.transmit(*sale(renderer="peppol")))


#: Ogni frase fra virgolette della pagina, e ciò che la fa dire al pacchetto.
SAID: dict[str, Callable[[], object]] = {
    "serve P.IVA oppure Codice Fiscale": lambda: _validate(buyer=_buyer(vat_number=None)),
    "CAP non valido (5 cifre)": lambda: _validate(buyer=_buyer(address=Address("Via", "123", "Roma", "RM"))),
    "aliquota 0 richiede una Natura IVA": lambda: _validate(lines=[LineItem("Servizio", 1, "10", 0)]),
    "deve essere di 7 caratteri": lambda: _validate(buyer=_buyer(sdi_code="ABC")),
    "deve contenere almeno una cifra": lambda: _validate(number="FT"),
    "serve un datetime.date, non datetime": lambda: _validate(date=datetime(2026, 12, 1, 9, 30)),
    "non un documento 'proforma'": lambda: get_renderer("fatturapa").render(
        ProForma("1", date(2026, 12, 1), SELLER, BUYER, [LineItem("Servizio", 1, "10", 22)])),  # type: ignore[arg-type]
    "credenziali mancanti": lambda: _send("sandbox"),
    "non sa ancora inviare a questo fornitore": lambda: _send("production", _without_adapter()),
    "Ambiente sconosciuto in EINVOICE_ENVIRONMENT": lambda: _send("sandbox", username="a", password="b"),
    "non è un indirizzo da usare così com'è": lambda: _send(
        "production", username="a", password="b", base_url="https://a:b@ws.example.com"),
    "la risposta all'invio non porta l'identificativo": _transmit_without_an_identifier,
    "è un file firmato (.p7m)": lambda: parse_invoice(_envelope()),
    "è un PDF: serve il file XML della fattura": lambda: parse_invoice(b"%PDF-1.7"),
    "Formato non riconosciuto": lambda: parse_invoice(b"<html/>"),
    "PKCS#12 non valido o passphrase errata": lambda: einvoice.sign_cades(b"<x/>", b"non e' un p12", "x"),
    "la partita IVA non supera la validazione": lambda: _finding(_buyer(vat_number="123")),
}
#: La prima dipende da ciò che è installato ed è provata altrove. La seconda la dice il browser.
ELSEWHERE = {"httpx non installato", "Failed to fetch"}


def _without_adapter() -> str:
    return next(key for key, preset in einvoice.PROVIDER_PRESETS.items() if preset.missing_adapter)


def _envelope() -> bytes:
    def tlv(tag: int, content: bytes) -> bytes:
        return bytes([tag, len(content)]) + content

    data = tlv(0x30, tlv(0x06, bytes.fromhex("2a864886f70d010701")) + tlv(0xA0, tlv(0x04, b"<x/>")))
    signed = tlv(0x30, tlv(0x02, b"\x01") + tlv(0x31, b"") + data)
    return tlv(0x30, tlv(0x06, bytes.fromhex("2a864886f70d010702")) + tlv(0xA0, signed))


def _finding(buyer: Party) -> None:
    invoice = Invoice(number="1", date=date(2026, 12, 1), seller=SELLER, buyer=buyer,
                      lines=[LineItem("Servizio", 1, "10", 22)])
    raise ValueError("; ".join(str(finding) for finding in invoice.check()))


def _quoted() -> set[str]:
    return {" ".join(phrase.split()) for phrase in re.findall(r"«([^»]+)»", PAGE)}


@pytest.mark.parametrize("phrase", sorted(SAID))
def test_the_quoted_message_is_what_the_package_says(phrase, monkeypatch):
    if "PKCS#12" in phrase:
        pytest.importorskip("cryptography")
    if "EINVOICE_ENVIRONMENT" in phrase:
        monkeypatch.setenv("EINVOICE_ENVIRONMENT", "staging")
    assert phrase in _quoted()
    with pytest.raises((errors.EInvoiceError, ValueError)) as caught:
        SAID[phrase]()
    assert phrase in str(caught.value)


def test_every_quoted_message_is_tried():
    assert _quoted() - set(SAID) - ELSEWHERE == set()


def test_the_sdi_codes_say_what_the_package_says():
    rows = re.findall(r"^\| (\d{5}) \| (.+?) \| (.+?) \|$", PAGE, re.MULTILINE)
    assert len(rows) >= 10
    for code, meaning, remedy in rows:
        known = describe_sdi_error(code)
        assert known is not None and (known.description, known.hint) == (meaning, remedy), code


def test_every_error_named_in_the_page_exists():
    named = set(re.findall(r"`([A-Z]\w+(?:Error|Rejected|Blocked|Unavailable|Unknown|Limited|Unreachable))`", PAGE))
    assert {"OutcomeUnknown", "ProductionBlocked"} <= named
    for name in named - {"ImportError"}:
        assert hasattr(errors, name) or hasattr(pdf, name), name


def test_retryable_is_the_one_of_the_table():
    for name, answer in re.findall(r"^\| `(\w+)` \| (sì|no) \|", PAGE, re.MULTILINE):
        assert getattr(errors, name).retryable is (answer == "sì"), name
