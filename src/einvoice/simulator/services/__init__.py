"""Un servizio per ogni forma di fornitore, per chiave di trasporto.

I fornitori con un adattatore loro (:mod:`einvoice.transport.adapters`) hanno anche un
servizio loro, sotto la stessa chiave del preset: si carica quando serve.
"""
from __future__ import annotations

from collections.abc import Mapping
from importlib import import_module
from typing import Any

from ...transport.adapters import needs_adapter
from ...transport.presets.model import ProviderPreset
from .aruba import ArubaService
from .base import Service, Settings, Webhook
from .fattureincloud import FattureInCloudService
from .files import FileService
from .hub import HubService
from .ksef import KsefService
from .pec import PecService
from .peppol import PeppolService
from .sdicoop import SdiCoopService
from .verifactu import VerifactuService
from .zucchetti import ZucchettiService

__all__ = ["ADAPTED", "SERVICES", "Service", "Settings", "Webhook", "service_class"]

SERVICES: dict[str, type[Service]] = {
    "hub": HubService, "infocert": HubService, "notartel": HubService, "wolters_kluwer": HubService,
    "aruba": ArubaService,
    "fattureincloud": FattureInCloudService, "fattureincloud_xml": FattureInCloudService,
    "sdi": FattureInCloudService,
    "peppol": PeppolService,
    "zucchetti": ZucchettiService,
    "ksef": KsefService,
    "sdicoop": SdiCoopService,
    "verifactu": VerifactuService,
    "pec": PecService,
    "file": FileService,
}

#: Chiave del preset → modulo di questa cartella e classe: le stesse chiavi di
#: :data:`einvoice.transport.adapters.ADAPTERS`.
ADAPTED: dict[str, str] = {
    "chorus_pro": "chorus_pro:ChorusProService",
    "efactura_anaf": "anaf:AnafService",
    "face_webservice": "face:FaceService",
    "sabis": "sabis:SabisService",
    "erechnung_at": "erechnung_at:ErechnungAtService",
    "isds": "isds:IsdsService",
    "apix": "apix:ApixService",
    "avalara": "avalara:AvalaraService",
    "basware": "basware:BaswareService",
    "b2brouter": "b2brouter:B2BRouterService",
    "fattura_per_tutti": "fattura_per_tutti:FatturaPerTuttiService",
    "bexio": "bexio:BexioService",
    "exact": "exact:ExactService",
    "billit": "billit:BillitService",
    "coupa": "cxml:CoupaService",
    "datev": "datev:DatevService",
    "docaposte": "docaposte:DocaposteService",
    "esker": "esker:EskerService",
    "ecosio": "ecosio:EcosioService",
    "fattura_elettronica_api": "fattura_elettronica_api:FatturaElettronicaApiService",
    "galaxygw": "galaxygw:GalaxyGatewayService",
    "infocert": "infocert:InfocertService",
    "inexchange": "inexchange:InExchangeService",
    "invoicetronic": "invoicetronic:InvoicetronicService",
    "iopole": "iopole:IopoleService",
    "maventa": "maventa:MaventaService",
    "openapi_it": "openapi_it:OpenapiService",
    "opuscapita": "opuscapita:OpusCapitaService",
    "pagero": "pagero:PageroService",
    "pennylane": "pennylane:PennylaneService",
    "qvalia": "qvalia:QvaliaService",
    "sage": "sage:SageService",
    "sap_business_network": "cxml:SapBusinessNetworkService",
    "saphety": "saphety:SaphetyService",
    "smartbill": "smartbill:SmartBillService",
    "sovos": "sovos:SovosService",
    "storecove": "storecove:StorecoveService",
    "tickstar": "galaxygw:GalaxyGatewayService",
    "tradeshift": "tradeshift:TradeshiftService",
    "unifiedpost": "unifiedpost:UnifiedpostService",
    "visma": "visma:VismaService",
}


def service_class(key: str, preset: ProviderPreset | None = None,
                  extra: Mapping[str, Any] | None = None) -> type[Service] | None:
    """Il servizio che risponde come questo fornitore, o come questo trasporto quando non è un
    preset; ``None`` se non ce n'è uno."""
    if preset is None or not needs_adapter(key, extra):
        return SERVICES.get(preset.transport if preset else key)
    module, _, name = ADAPTED[key].partition(":")
    found: type[Service] = getattr(import_module(f"{__name__}.{module}"), name)
    return found
