"""Gli adattatori dei fornitori che l'hub configurabile da solo non raggiunge.

Il :class:`~einvoice.transport.generic_hub.GenericHubTransport` copre chi prende un file
con una richiesta e ne rilegge lo stato con un'altra: lì basta il preset. Chi vuole più
chiamate per un invio, una busta attorno al documento o la fattura campo per campo ha un
modulo qui.

Un adattatore è un ``GenericHubTransport`` che riscrive le chiamate diverse e tiene il
resto: indirizzi, ambienti, accesso, parole degli stati. La scheda del fornitore resta
``transport="hub"``, quindi chi costruisce con ``get_transport("hub", …)`` lo trova senza
cambiare niente. Il suo servizio nel simulatore sta in :mod:`einvoice.simulator.services`,
con la stessa chiave. Chi parla SOAP (FACe, e-Rechnung.gv.at, le caselle ceche) parte da
:class:`~einvoice.transport.base.Transport`: dell'hub non userebbe niente.

Chi chiama tiene l'hub configurabile quando dice lui come si manda un documento:

* con un suo ``extra["upload_path"]``;
* con la forma della 0.12 (senza ``environment=``) e un indirizzo suo, dove risponde un
  servizio che parla già la forma di allora.
"""
from __future__ import annotations

from collections.abc import Mapping
from importlib import import_module
from typing import TYPE_CHECKING, Any

from .._legacy import is_elsewhere, is_legacy

if TYPE_CHECKING:
    from ..base import Transport, TransportConfig

__all__ = ["ADAPTERS", "adapter_class", "needs_adapter"]

#: Chiave del preset → modulo di questa cartella e classe.
ADAPTERS: dict[str, str] = {
    "chorus_pro": "chorus_pro:ChorusProTransport",
    "efactura_anaf": "anaf:AnafTransport",
    "face_webservice": "face:FaceTransport",
    "sabis": "sabis:SabisTransport",
    "erechnung_at": "erechnung_at:ErechnungAtTransport",
    "isds": "isds:IsdsTransport",
    "apix": "apix:ApixTransport",
    "avalara": "avalara:AvalaraTransport",
    "basware": "basware:BaswareTransport",
    "b2brouter": "b2brouter:B2BRouterTransport",
    "fattura_elettronica_api": "fattura_elettronica_api:FatturaElettronicaApiTransport",
    "fattura_per_tutti": "fattura_per_tutti:FatturaPerTuttiTransport",
    "bexio": "bexio:BexioTransport",
    "exact": "exact:ExactTransport",
    "billit": "billit:BillitTransport",
    "coupa": "cxml:CoupaTransport",
    "datev": "datev:DatevTransport",
    "docaposte": "docaposte:DocaposteTransport",
    "esker": "esker:EskerTransport",
    "ecosio": "ecosio:EcosioTransport",
    "galaxygw": "galaxygw:GalaxyGatewayTransport",
    "infocert": "infocert:InfocertTransport",
    "inexchange": "inexchange:InExchangeTransport",
    "invoicetronic": "invoicetronic:InvoicetronicTransport",
    "iopole": "iopole:IopoleTransport",
    "maventa": "maventa:MaventaTransport",
    "openapi_it": "openapi_it:OpenapiTransport",
    "opuscapita": "opuscapita:OpusCapitaTransport",
    "pagero": "pagero:PageroTransport",
    "pennylane": "pennylane:PennylaneTransport",
    "qvalia": "qvalia:QvaliaTransport",
    "sage": "sage:SageTransport",
    "sap_business_network": "cxml:SapBusinessNetworkTransport",
    "saphety": "saphety:SaphetyTransport",
    "smartbill": "smartbill:SmartBillTransport",
    "sovos": "sovos:SovosTransport",
    "storecove": "storecove:StorecoveTransport",
    "tickstar": "galaxygw:GalaxyGatewayTransport",
    "tradeshift": "tradeshift:TradeshiftTransport",
    "unifiedpost": "unifiedpost:UnifiedpostTransport",
    "visma": "visma:VismaTransport",
}


def needs_adapter(key: str, extra: Mapping[str, Any] | None = None) -> bool:
    """Questo fornitore ha un adattatore suo, e chi chiama non ha scritto lui dove va il
    documento."""
    from ..presets import PROVIDER_PRESETS

    preset = PROVIDER_PRESETS.get(key)
    return key in ADAPTERS and preset is not None and not preset.own_upload(extra or {})


def adapter_class(config: TransportConfig) -> type[Transport] | None:
    """L'adattatore per questa configurazione, o ``None``: allora vale l'hub."""
    from ..presets import PROVIDER_PRESETS

    key = (config.name or "").lower()
    if not needs_adapter(key, config.extra):
        return None
    if is_legacy(config) and is_elsewhere(PROVIDER_PRESETS[key], config.base_url):
        return None
    module, _, name = ADAPTERS[key].partition(":")
    found: type[Transport] = getattr(import_module(f"{__name__}.{module}"), name)
    return found
