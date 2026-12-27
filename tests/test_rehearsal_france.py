"""La prova generale sulle piattaforme francesi, e dove il file dipende dal paese dell'azienda."""
import asyncio
import warnings
from dataclasses import replace

import pytest

from einvoice.errors import EInvoiceWarning
from einvoice.transport import (
    ProviderAccount,
    rehearse,
    specimen_invoice,
    specimen_tax_id,
    transport_for_provider,
)
from einvoice.transport.adapters._french_invoice import french_invoice_in, refusals
from test_rehearsal import _Behind, seller

#: Il secondo numero d'esempio: il primo è quello del cliente.
_VAT = specimen_tax_id("FR", 1)
#: Come le configura un'impresa francese. Sovos legge il paese dal numero dell'azienda.
PLATFORMS = {"docaposte": {}, "esker": {}, "iopole": {}, "pennylane": {}, "sage": {},
             "sovos": {"company_id": f"FR{_VAT}"}}
_PEPPOL = b"urn:fdc:peppol.eu:2017:poacc:billing:3.0"


def _french_seller():
    """Chi vende ha scritto il suo SIREN e il suo indirizzo."""
    return replace(seller("FR"), vat_number=_VAT, registration_number=_VAT[-9:], endpoint_id=_VAT[-9:],
                   endpoint_scheme="0225")


def _rehearsed(key, invoice, **more):
    more.setdefault("environment", "simulator")
    return asyncio.run(rehearse(transport_for_provider(key, **{**PLATFORMS.get(key, {}), **more}), invoice))


@pytest.mark.parametrize("key", PLATFORMS)
def test_a_french_company_sends_an_invoice_of_the_reform(key):
    """Una UBL di Peppol così com'è una piattaforma francese la respinge."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", EInvoiceWarning)
        rehearsal = _rehearsed(key, specimen_invoice(_french_seller()))
    assert rehearsal.ok, rehearsal.problem
    assert refusals(french_invoice_in(rehearsal.document)) == []


@pytest.mark.parametrize("key", PLATFORMS)
def test_it_says_what_the_seller_has_not_written_yet(key):
    """Il SIREN è un dato di chi vende: la prova dice che manca, e nient'altro sulle regole francesi."""
    with pytest.warns(EInvoiceWarning, match="SIREN di chi vende") as told:
        assert _rehearsed(key, specimen_invoice(seller("FR"))).ok
    [warned] = told
    assert "cadre" not in str(warned.message) and "nota" not in str(warned.message)


def test_it_starts_in_the_test_environment_of_esker_too():
    """Lì una fattura che non rispetta le regole non parte nemmeno: il suo numero sarebbe perso."""
    rehearsal = _rehearsed("esker", specimen_invoice(_french_seller()), environment="sandbox", client_id="x",
                           client_secret="y", confirm_test_credentials=True, wire=_Behind("esker", "accepted"))
    assert (rehearsal.environment, rehearsal.ok, rehearsal.problem) == ("sandbox", True, "")


@pytest.mark.parametrize("key", ["docaposte", "iopole", "pennylane"])
@pytest.mark.parametrize("invoice", [
    lambda: specimen_invoice(_french_seller(), recipient="consumer"),
    lambda: specimen_invoice(_french_seller(), buyer=seller("DE")), lambda: specimen_invoice(seller("DE"))])
def test_outside_the_reform_the_invoice_is_the_usual_one(key, invoice):
    assert _PEPPOL in _rehearsed(key, invoice()).document


@pytest.mark.parametrize(("country", "words"), [
    ("FR", b"urn:cen.eu:en16931:2017<"), ("IT", b"FatturaElettronica"), ("DE", _PEPPOL)])
def test_sovos_gets_the_file_of_the_country_of_the_company(country, words):
    sells = _french_seller() if country == "FR" else seller(country)
    vat = sells.vat_number if sells.vat_number.startswith(country) else f"{country}{sells.vat_number}"
    rehearsal = _rehearsed("sovos", specimen_invoice(sells), company_id=vat)
    assert rehearsal.ok, rehearsal.problem
    assert words in rehearsal.document


def test_it_starts_before_anyone_says_which_company_it_is():
    assert asyncio.run(rehearse(ProviderAccount("sovos").transport(), specimen_invoice(_french_seller()))).ok


def test_the_example_company_can_be_found_in_the_french_directory():
    """Il SIREN, e l'indirizzo elettronico che gli corrisponde."""
    buyer = specimen_invoice(_french_seller()).buyer
    assert buyer.registration_number == buyer.vat_number[-9:] == buyer.endpoint_id
    assert buyer.endpoint_scheme == "0225" and buyer.vat_number != _VAT
    abroad = specimen_invoice(seller("DE")).buyer
    assert abroad.registration_number is None and abroad.endpoint_id is None


def test_an_invoice_that_arrives_says_each_siren_once():
    transport = transport_for_provider("esker", environment="simulator")
    [arrived, *_] = asyncio.run(_all_received(transport))
    assert arrived.content.count(b'schemeID="0002"') == 2


async def _all_received(transport):
    return [document async for document in transport.received()]
