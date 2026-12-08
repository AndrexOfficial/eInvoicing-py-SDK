"""Country / format renderers."""
from .base import (
    InvoiceRenderer,
    RenderedDocument,
    available_renderers,
    get_renderer,
    register_renderer,
)
from .cii import FACTURX_PROFILES, CiiRenderer, build_cii_xml
from .fatturapa import FatturaPARenderer, build_fattura_xml, build_simplified_fattura_xml
from .ksef import KsefDetails, KsefRenderer, build_ksef_xml
from .ubl import UblRenderer, build_ubl_xml

register_renderer("fatturapa", FatturaPARenderer)
register_renderer("ubl", UblRenderer)
register_renderer("peppol", UblRenderer)   # alias
register_renderer("cii", CiiRenderer)
register_renderer("facturx", CiiRenderer)  # alias — Factur-X is CII
register_renderer("zugferd", CiiRenderer)  # alias — ZUGFeRD is CII
register_renderer("ksef", KsefRenderer)    # Polonia: KSeF FA(3)

# Spagna: Facturae 3.2.2 (FACe e B2B) e il messaggio dei registri VERI*FACTU.
# VerifactuRenderer vive in einvoice.verifactu, che importa solo formats.base.
from ..verifactu import VerifactuRenderer  # noqa: E402
from .facturae import FacturaeDetails, FacturaeRenderer, build_facturae_xml  # noqa: E402

register_renderer("facturae", FacturaeRenderer)
register_renderer("verifactu", VerifactuRenderer)

__all__ = [
    "InvoiceRenderer",
    "RenderedDocument",
    "get_renderer",
    "register_renderer",
    "available_renderers",
    "FatturaPARenderer",
    "UblRenderer",
    "CiiRenderer",
    "FACTURX_PROFILES",
    "build_fattura_xml",
    "build_simplified_fattura_xml",
    "build_ubl_xml",
    "build_cii_xml",
    "KsefRenderer",
    "KsefDetails",
    "build_ksef_xml",
    "FacturaeRenderer",
    "FacturaeDetails",
    "build_facturae_xml",
    "VerifactuRenderer",
]
