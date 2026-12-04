"""Il trasporto ``mock``: l'ambiente simulato dietro l'interfaccia di ogni canale.

    transport = get_transport("mock", TransportConfig(name="mock", extra={
        "scenario": "rejected:00404",   # facoltativo: di norma "auto"
        "step_seconds": 5,              # facoltativo: di norma tutto subito
    }))
    engine = EInvoiceEngine(renderer_for_country("IT"), transport)

Si usa come qualunque altro trasporto, ed è questo il punto: il codice che in
produzione parla con un intermediario si prova senza cambiarlo, scegliendo il
canale per nome. Non apre connessioni e non ha dipendenze.

Le opzioni stanno in ``TransportConfig.extra``:

``scenario``
    Cosa deve succedere (:data:`einvoice.mock.SCENARIOS`). ``"auto"`` è ciò che
    la rete farebbe con quel documento.
``step_seconds``
    La distanza fra un passo e l'altro. ``0`` = l'invio restituisce già l'esito
    finale; ``"nominal"`` = i tempi veri della rete.
``country`` / ``b2g``
    Il paese dell'emittente e se il destinatario è una pubblica
    amministrazione, quando il documento da solo non lo dice.
``environment``
    Un :class:`MockEnvironment` proprio. Senza, si usa quello condiviso dal
    processo: ed è giusto così, perché lo stato di un documento non dipende
    dalla memoria (vedi :mod:`einvoice.mock.environment`).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ..enums import NotificationType
from ..formats.base import RenderedDocument
from ..lifecycle import Notification
from ..transport.base import SubmissionResult, Transport, TransportConfig, TransportStatus
from .environment import _UNSET, MockEnvironment, default_environment

__all__ = ["MockTransport"]


class MockTransport(Transport):
    name = "mock"

    def __init__(self, config: TransportConfig | None = None, *,
                 environment: MockEnvironment | None = None) -> None:
        super().__init__(config or TransportConfig(name="mock"))
        configured = self.config.extra.get("environment")
        self.environment: MockEnvironment = (
            environment or (configured if isinstance(configured, MockEnvironment) else None)
            or default_environment())

    def _step(self) -> Any:
        value = self.config.extra.get("step_seconds", _UNSET)
        if value in ("nominal", "real"):
            return None
        return value

    async def transmit(self, rendered: RenderedDocument, invoice: Any) -> SubmissionResult:
        extra = self.config.extra
        submission = self.environment.submit(
            rendered, invoice, country=extra.get("country"), b2g=extra.get("b2g"),
            scenario=extra.get("scenario"), step=self._step())
        result = self.environment.result(submission)
        result.transport = self.config.name or self.name
        return result

    async def fetch_status(self, provider_id: str) -> TransportStatus:
        status = self.environment.status(provider_id)
        status.transport = self.config.name or self.name
        return status

    def parse_notification(self, payload: dict) -> Notification | None:
        """Una notifica dell'ambiente di mock, nella forma di un webhook.

        Accetta ciò che :meth:`MockEvent.to_dict` produce: è il modo di provare
        il ricevitore di notifiche di un'applicazione senza un intermediario
        che le mandi.
        """
        kind = payload.get("notification")
        if not kind:
            return None
        try:
            notification_type = NotificationType(kind)
        except ValueError:
            return None
        moment = payload.get("at")
        return Notification(
            type=notification_type,
            positive=bool(payload.get("positive", True)),
            sdi_id=payload.get("network_id") or payload.get("sdi_id"),
            message=payload.get("message"),
            at=datetime.fromisoformat(moment) if isinstance(moment, str) else None,
            raw=dict(payload),
        )
