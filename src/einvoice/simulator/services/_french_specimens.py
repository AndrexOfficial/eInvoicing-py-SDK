"""Le fatture d'esempio di una plateforme agréée: ciò che le regole francesi chiedono e che il renderer UBL di
questo pacchetto non scrive.

Il «cadre de facturation», il SIREN, gli indirizzi con lo schema 0225 e le tre note sono quelli di
``BR-FR-Flux2-Schematron-UBL.sch``, versione 1.4.0.4, in https://github.com/fnfempe/France_RFE sotto
``FNFE_RFE_INVOICE``, letto il 2026-12-26.
"""
from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from datetime import date

from ..._xml import parse_untrusted, serialize
from ...formats.ubl import CAC, CBC, INV_NS, UblRenderer
from ...transport.rehearsal import example_company, specimen_invoice
from ..arrivals import Arrivals
from ..ids import TEXT_MARK

__all__ = ["FrenchArrivals", "specimen_for"]

_SPACES = {"": INV_NS, "cac": CAC, "cbc": CBC}
_PREFIXES = {uri: f"{prefix}:" if prefix else "" for prefix, uri in _SPACES.items()}
#: Una fattura di beni ancora da pagare.
_MODE = "B1"
_NOTES = {"PMT": "Indemnité forfaitaire pour frais de recouvrement : 40 euros.",
          "PMD": "Pénalités de retard : trois fois le taux d'intérêt légal.",
          "AAB": "Pas d'escompte pour paiement anticipé."}


class FrenchArrivals(Arrivals):
    """Le fatture che arrivano: una piattaforma francese ha già controllato che abbiano tutto."""

    def _written(self, day: date) -> tuple[bytes, str]:
        content, filename = super()._written(day)
        return _made_french(content), filename


def specimen_for(key: str, day: date) -> bytes:
    """La fattura che sta dietro l'identificativo di un altro processo: il file è rimasto là, qui ce n'è una
    d'esempio, sempre la stessa."""
    seller, buyer = (example_company(name, "FR", nth) for name, nth in (
        ("Fornitore d'esempio", 1), ("Cliente d'esempio", 0)))
    number = TEXT_MARK + hashlib.sha256(key.encode()).hexdigest()[:12].upper()
    invoice = specimen_invoice(seller, buyer=buyer, number=number, on=day)
    return _made_french(UblRenderer().render(invoice).content)


def _made_french(content: bytes) -> bytes:
    """Una UBL del pacchetto, coi dati che mancano."""
    root = parse_untrusted(content)
    _find(root, "cbc:CustomizationID").text = "urn:cen.eu:en16931:2017"
    _find(root, "cbc:ProfileID").text = _MODE
    after_kind = list(root).index(_find(root, "cbc:InvoiceTypeCode")) + 1
    for place, (code, text) in enumerate(_NOTES.items(), after_kind):
        note = ET.Element(f"{{{CBC}}}Note")
        note.text = f"#{code}#{text}"
        root.insert(place, note)
    for party in root.iter(f"{{{CAC}}}Party"):
        siren = (_find(party, "cac:PartyTaxScheme/cbc:CompanyID").text or "")[-9:]
        address = _find(party, "cbc:EndpointID")
        address.text = siren
        address.set("schemeID", "0225")
        entity = _find(party, "cac:PartyLegalEntity")
        registered = entity.find("cbc:CompanyID", _SPACES)
        if registered is None:
            registered = ET.SubElement(entity, f"{{{CBC}}}CompanyID")
        registered.text = siren
        registered.set("schemeID", "0002")
    for one in root.iter():
        uri, _, name = one.tag[1:].partition("}")
        one.tag = f"{_PREFIXES[uri]}{name}"
    return serialize(root, _SPACES)


def _find(parent: ET.Element, path: str) -> ET.Element:
    found = parent.find(path, _SPACES)
    assert found is not None, f"il renderer UBL non scrive più {path}"
    return found
