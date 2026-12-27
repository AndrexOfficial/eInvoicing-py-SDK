"""Esker, plateforme agréée: il Flow Service della norma francese, con l'indirizzo e i controlli suoi.

Il contratto sta sotto https://doc.esker.com/eskerondemand/cv_ly/en/manager/Content/, letto il 2026-12-26:
``REST/PDP/Flow API/v1.3.0/`` per le chiamate, ``REST/POST_token.html`` per l'accesso,
``Processes/PDP/ComplianceChecks.html`` per i controlli.

Una fattura respinta da Esker brucia il suo numero: corretta, va rimandata con un altro. Ciò che di sicuro
non passa si ferma qui.
"""
from __future__ import annotations

from ..._notice import notice
from ...errors import ValidationError
from ...formats.base import InvoiceRenderer
from ...models import Invoice
from ..environment import Environment
from ._flow_service import FlowServiceTransport
from ._french_invoice import FRENCH_ADDRESS, FrenchInvoice, refusals, specimen_renderer

__all__ = ["EskerTransport"]


def _address_refused(invoice: FrenchInvoice) -> list[str]:
    """La regola che ha solo Esker: «The scheme identifier of this address must be 0225. Otherwise, the invoice is
    rejected by Esker PA». L'indirizzo è di chi la manda, e chi vende è in Francia."""
    if invoice.seller.country != "FR" or not invoice.sender.address or invoice.sender.scheme == FRENCH_ADDRESS:
        return []
    who = "chi compra" if invoice.self_billed else "chi vende"
    return [f"l'indirizzo elettronico di {who}, che la manda, non è francese (schema {FRENCH_ADDRESS})"]


class EskerTransport(FlowServiceTransport):
    """L'API di Esker per la riforma francese."""

    service = "/api/frb2b/flow-service"

    def _specimen_renderer(self, invoice: Invoice) -> InvoiceRenderer | None:
        return specimen_renderer(invoice)

    def _accepts(self, invoice: FrenchInvoice) -> None:
        """Le regole francesi, che Esker applica alle fatture di chi vende dalla Francia, e la sua.

        Nel simulatore è un avviso: chi prova il giro completo lo fa anche con una fattura scritta senza le
        opzioni francesi del renderer (``process`` e ``notes``).
        """
        why = [*refusals(invoice), *_address_refused(invoice)]
        if not why:
            return
        told = (f"{self.name} respinge questa fattura, e il suo numero poi non si può più usare: {'; '.join(why)}. "
                "Le regole sono quelle di FNFE-MPE, versione 1.4.0.4, e di Esker.")
        if self._gate.environment is not Environment.SIMULATOR:
            raise ValidationError(f"{told} Non è partita.")
        notice(f"{told} Il simulatore la prende, in produzione non partirebbe.")
