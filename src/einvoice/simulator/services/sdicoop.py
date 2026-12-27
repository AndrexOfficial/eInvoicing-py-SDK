"""SdICoop: i servizi web del Sistema di Interscambio, per i canali accreditati.

Le forme vengono dai WSDL e dagli XSD ufficiali che l'adattatore cita
(``RiceviFile``, ``NotificaEsito``, ``TrasmissioneFatture``): la risposta porta
``IdentificativoSdI``, ``DataOraRicezione`` e, se il file non entra, ``Errore``.
Lo scarto fiscale arriva dopo, come chiamata di SdI al proprio endpoint: qui sono
le notifiche di :meth:`SdiCoopService.webhooks`, buste SOAP con MTOM.

I codici sincroni si chiedono per nome: ``rejected:EI02`` (servizio non
disponibile), ``rejected:EI03`` (utente non abilitato), ``rejected:ES00`` per la
notifica d'esito del committente.

**Il certificato.** Con la mutua autenticazione un certificato sbagliato ferma
il collegamento prima di qualunque risposta: ``bad_credentials`` e
``expired_token`` qui sono un collegamento che non si apre.
"""
from __future__ import annotations

import base64
import re
from datetime import datetime
from typing import ClassVar
from xml.sax.saxutils import escape

from ...mock.model import MockEvent
from ...mock.sdi import build_receipt, receipt_filename
from ..arrivals import Arrivals, SimulatedArrival
from ..model import NotSent, SimRequest, SimResponse, decode_base64, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import COMMON_OPERATIONS, Fault, Plan
from . import soap
from .base import Service, Settings, Webhook
from .elements import children, local_name

__all__ = ["SdiCoopService"]

_SENDING = "http://www.fatturapa.gov.it/sdi/ws/trasmissione/v1.0/types"
_RECEIVING = "http://www.fatturapa.gov.it/sdi/ws/ricezione/v1.0/types"
#: Il nome di un file per SdI (``nomeFile_Type``).
_NAME = re.compile(r"[a-zA-Z0-9_.]{9,50}")
#: Ricevuta → (elemento, ``soapAction``) sull'endpoint TrasmissioneFatture.
_CALLS = {
    "RC": ("ricevutaConsegna", "RicevutaConsegna"),
    "MC": ("notificaMancataConsegna", "NotificaMancataConsegna"),
    "NS": ("notificaScarto", "NotificaScarto"),
    "NE": ("notificaEsito", "NotificaEsito"),
    "DT": ("notificaDecorrenzaTermini", "NotificaDecorrenzaTermini"),
    "AT": ("attestazioneTrasmissioneFattura", "AttestazioneTrasmissioneFattura"),
}


class SdiCoopService(Service):
    shape = "sdicoop"
    operations: ClassVar[tuple[str, ...]] = (*COMMON_OPERATIONS, "outcome")

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self._arrivals = Arrivals(settings, network)

    def route(self, request: SimRequest) -> str | None:
        if request.method != "POST":
            return None
        return {"RiceviFile": "send", "NotificaEsito": "outcome"}.get(
            soap.soap_action(request.headers))

    def authorized(self, request: SimRequest) -> bool:
        return True  # il certificato si presenta nel TLS, che qui non c'è

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        return text_response(f"<html><body><h1>{status}</h1>{escape(message)}</body></html>", status)

    def refuse(self, fault: Fault, operation: str) -> SimResponse:
        if fault.name in ("bad_credentials", "expired_token"):
            raise NotSent("Certificato del canale rifiutato durante il TLS (simulato)")
        if fault.name == "forbidden":
            return self._refused("EI03") if operation == "send" else self._outcome("ES00")
        return super().refuse(fault, operation)

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        payload = soap.read_payload(request.body, request.header("Content-Type"))
        wanted = "fileSdIAccoglienza" if operation == "send" else "fileSdI"
        if payload is None or local_name(payload) != wanted:
            return soap.fault("Client", f"Atteso l'elemento {wanted} nel corpo della busta")
        fields = children(payload)
        name = fields.get("NomeFile", "")
        if not _NAME.fullmatch(name):
            return soap.fault("Client", f"NomeFile non valido: {name!r}")
        code = plan.outcome.partition(":")[2]
        if operation == "outcome":
            return self._outcome(code if code.startswith("ES") else "ES01")
        content = decode_base64(fields.get("File"))
        if code.startswith("EI") or not content:
            return self._refused(code if content else "EI01")
        submission = self.network.submit(content, filename=name, plan=plan, standard="fatturapa")
        self.network.remember(name, submission, plan)
        return self._received(submission.network_id, submission.submitted_at)

    def _refused(self, code: str) -> SimResponse:
        # Lo schema vuole un identificativo anche qui; cosa ci scriva SdI non è detto.
        return self._received(self.network.ids.digits(), self.network.now(), code)

    @staticmethod
    def _received(sdi_id: str, at: datetime, error: str = "") -> SimResponse:
        failed = f"<Errore>{escape(error)}</Errore>" if error else ""
        return soap.answer(
            f'<t:rispostaSdIRiceviFile xmlns:t="{_SENDING}">'
            f"<IdentificativoSdI>{sdi_id}</IdentificativoSdI>"
            f"<DataOraRicezione>{at.isoformat()}</DataOraRicezione>{failed}"
            "</t:rispostaSdIRiceviFile>")

    @staticmethod
    def _outcome(code: str) -> SimResponse:
        return soap.answer(f'<t:rispostaSdINotificaEsito xmlns:t="{_RECEIVING}">'
                           f"<Esito>{code}</Esito></t:rispostaSdINotificaEsito>")

    # ── le fatture ricevute ───────────────────────────────────────────
    @property
    def arrivals(self) -> Arrivals:
        return self._arrivals

    def arrival_webhooks(self) -> list[Webhook]:
        """Le chiamate di SdI sull'endpoint ``RicezioneFatture``: la fattura coi metadati."""
        return [self._delivery(arrival) for arrival in self._arrivals.all()]

    def _delivery(self, arrival: SimulatedArrival) -> Webhook:
        metadata = build_receipt("MT", flow="b2b", sdi_id=arrival.sdi_id, invoice_filename=arrival.filename,
                                 content=arrival.content, received_at=arrival.at)
        content = (f'<t:fileSdIConMetadati xmlns:t="{_RECEIVING}">'
                   f"<IdentificativoSdI>{arrival.sdi_id}</IdentificativoSdI>"
                   f"<NomeFile>{arrival.filename}</NomeFile><File>{{file}}</File>"
                   f"<NomeFileMetadati>{receipt_filename(arrival.filename, 'MT')}</NomeFileMetadati>"
                   f"<Metadati>{base64.b64encode(metadata.content).decode('ascii')}</Metadati>"
                   "</t:fileSdIConMetadati>")
        body, headers = soap.with_attachment(
            content, arrival.content, seed=f"{arrival.sdi_id}_MT",
            action="http://www.fatturapa.it/RicezioneFatture/RiceviFattureSdI")
        return Webhook(provider_id=arrival.key, kind="MT", at=arrival.at, body=body, headers=headers,
                       payload={"body": body, "content_type": headers["Content-Type"]})

    # ── le chiamate di SdI ────────────────────────────────────────────
    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        return [self._call(document, event) for event in self.network.notified(document)
                if event.artifact is not None]

    def _call(self, document: SimulatedDocument, event: MockEvent) -> Webhook:
        artifact = event.artifact
        assert artifact is not None  # filtrato da chi chiama
        element, operation = _CALLS[artifact.kind]
        content = (f'<t:{element} xmlns:t="{_SENDING}">'
                   f"<IdentificativoSdI>{document.network_id}</IdentificativoSdI>"
                   f"<NomeFile>{artifact.name}</NomeFile><File>{{file}}</File></t:{element}>")
        body, headers = soap.with_attachment(
            content, artifact.content, seed=f"{document.network_id}_{event.key}".replace("+", "p"),
            action=f"http://www.fatturapa.it/TrasmissioneFatture/{operation}")
        return Webhook(provider_id=document.key, kind=event.key, at=event.at, body=body,
                       payload={"body": body, "content_type": headers["Content-Type"]},
                       headers=headers)
