"""La PEC: il file parte come allegato, le risposte arrivano nella casella.

Chi spedisce riceve due famiglie di messaggi, e qui ci sono entrambe:

* le ricevute del gestore (RFC 6109): accettazione, poi avvenuta consegna, con il
  messaggio mandato in allegato;
* le ricevute di SdI, ognuna nella sua busta di trasporto, dall'indirizzo da usare
  da lì in poi (:data:`SIMULATED_SDI_ADDRESS`).

Due operazioni in più per i guasti: ``unreachable@accept`` è un avviso di non
accettazione, ``unreachable@deliver`` un avviso di mancata consegna. In entrambi i
casi SdI non riceve niente.

La posta non passa da HTTP: il server locale non la serve.
"""
from __future__ import annotations

import io
import zipfile
from datetime import datetime
from typing import ClassVar

from ...errors import ProviderError
from ...mock.model import MockEvent
from ...mock.sdi import build_receipt, receipt_filename, sdi_identifier
from ..arrivals import SimulatedArrival
from ..mail import Mailbox
from ..model import AnswerLost, SimRequest, SimResponse, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import COMMON_OPERATIONS, Plan
from .base import Service, Settings, Webhook
from .pec_messages import Original, Stamp, certification, sdi_message, transport_envelope

__all__ = ["SIMULATED_SDI_ADDRESS", "PecMailbox", "PecService"]

SDI_DOMAIN = "pec.fatturapa.it"
#: L'indirizzo che SdI assegna. Quello vero ha un numero (``sdi01``): questo no,
#: così chi lo conserva per sbaglio non spedisce fatture a una casella vera.
SIMULATED_SDI_ADDRESS = f"simulatore@{SDI_DOMAIN}"
#: RFC 6109 §3.1.1: il limite di legge per un messaggio.
_MAX_BYTES = 30 * 1024 * 1024


class PecMailbox(Mailbox):
    """La casella di chi spedisce."""

    def __init__(self, network: SimulatedNetwork) -> None:
        super().__init__(network.now)
        self._network = network

    def stamp(self, domain: str, at: datetime | None = None) -> Stamp:
        return Stamp(domain, at or self._network.now(),
                     f"{self._network.ids.text()}@{domain}")

    def deliver_from_sdi(self, files: list[tuple[str, bytes]], to: str,
                         at: datetime | None = None) -> None:
        """Un messaggio di SdI, nella busta di trasporto del suo gestore."""
        stamp = self.stamp(SDI_DOMAIN, at)
        original = Original(sdi_message(files, self.stamp(SDI_DOMAIN, at),
                                        sender=SIMULATED_SDI_ADDRESS, to=to))
        self.deliver(transport_envelope(original, stamp, to=to), stamp.at)

    def deliver_invoice(self, content: bytes, filename: str, *, to: str = "",
                        flow: str = "b2b", at: datetime | None = None) -> None:
        """Una fattura ricevuta: SdI la manda con il suo file di metadati."""
        when = at or self._network.now()
        metadata = build_receipt("MT", flow=flow, sdi_id=sdi_identifier(content, filename),
                                 invoice_filename=filename, content=content, received_at=when)
        self.deliver_from_sdi(
            [(filename, content), (receipt_filename(filename, "MT"), metadata.content)],
            to or "simulator@pec.simulator.invalid", when)


class PecService(Service):
    shape = "pec"
    operations: ClassVar[tuple[str, ...]] = (*COMMON_OPERATIONS, "accept", "deliver")

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        self.mailbox = PecMailbox(network)
        folder = str(settings.extra.get("mailbox") or "INBOX")
        quoted = len(folder) > 1 and folder[0] == folder[-1] == '"'
        self.folders = frozenset({folder[1:-1] if quoted else folder})

    # ── HTTP: niente ──────────────────────────────────────────────────
    def route(self, request: SimRequest) -> str | None:
        return None

    def authorized(self, request: SimRequest) -> bool:
        return False

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        return self.error(404, "La PEC non risponde in HTTP")

    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        return text_response(message, status, "text/plain; charset=utf-8")

    # ── spedire ───────────────────────────────────────────────────────
    def accepts_login(self, user: str, password: str) -> bool:
        return self.accepts("username", user) and self.accepts("password", password)

    def reaches(self, address: str) -> bool:
        """Dal simulatore si scrive solo a SdI."""
        return address.lower().endswith("@" + SDI_DOMAIN)

    def take(self, content: bytes, sender: str, recipients: list[str], plan: Plan, *,
             accepted: bool = True, delivered: bool = True) -> None:
        """Il gestore ha preso il messaggio: scrive le ricevute e lo passa a SdI.

        :raises AnswerLost: la fattura porta il segno ``[mock:timeout]``.
        """
        original = Original(content)
        problem = _formal_problem(original, sender, recipients, len(content)) or (
            "" if accepted else "Il gestore non accetta il messaggio (simulato)")
        if not problem and delivered:
            self._to_sdi(original, plan, sender)
        domain = sender.rpartition("@")[2] or "pec.simulator.invalid"
        self._certify("non-accettazione" if problem else "accettazione", original, sender, domain,
                      error="altro" if problem else "nessuno", detail=problem)
        if problem:
            return
        if not delivered:
            self._certify("errore-consegna", original, sender, domain, recipient=recipients[0],
                          error="no-dest", detail="La casella di destinazione non risponde (simulato)")
            return
        self._certify("avvenuta-consegna", original, sender, SDI_DOMAIN,
                      recipient=recipients[0], attach=True)

    def _certify(self, kind: str, original: Original, sender: str, domain: str, *,
                 recipient: str = "", error: str = "nessuno", detail: str = "",
                 attach: bool = False) -> None:
        stamp = self.mailbox.stamp(domain)
        self.mailbox.deliver(certification(kind, original, stamp, to=sender, recipient=recipient,
                                           error=error, detail=detail, attach=attach), stamp.at)

    def _to_sdi(self, original: Original, plan: Plan, sender: str) -> None:
        """I file del messaggio affidati a SdI, che li giudica uno per uno."""
        try:
            submitted = [(name, self.network.submit(content, filename=name, plan=plan,
                                                    standard="fatturapa"))
                         for name, content in _files(original)]
        except ProviderError as exc:
            raise AnswerLost(str(exc), processed=False) from exc
        for name, submission in submitted:
            self.network.remember(name, submission, plan, owner=sender)

    # ── ricevere ──────────────────────────────────────────────────────
    def receive(self, content: bytes, filename: str, at: datetime | None) -> SimulatedArrival:
        name = filename or self.file_name(content)
        self.mailbox.deliver_invoice(content, name, at=at)
        message = self.mailbox.messages[-1]
        return SimulatedArrival(f"{message.uid}/{name}", content, name, message.at)

    def arrive(self) -> None:
        """Porta nella casella ciò che SdI ha scritto fin qui.

        Con ``late_acceptance`` le prime letture trovano solo le ricevute del
        gestore.
        """
        for document in self.network.documents.values():
            if document.pending_reads > 0:
                document.pending_reads -= 1
                continue
            told = document.notes.get("told", 0)
            events = [e for e in self.network.events(document) if e.artifact is not None]
            document.notes["told"] = len(events)
            news = events[told:]
            for event in reversed(news) if document.plan.out_of_order else news:
                self._tell(document, event)

    def _tell(self, document: SimulatedDocument, event: MockEvent) -> None:
        artifact = event.artifact
        assert artifact is not None  # filtrato da chi chiama
        for _ in range(document.plan.repeat):
            self.mailbox.deliver_from_sdi([(artifact.name, artifact.content)],
                                          document.notes["owner"], event.at)

    def webhooks(self, document: SimulatedDocument) -> list[Webhook]:
        """Le ricevute di SdI fuori dai messaggi, per chi le legge per conto suo."""
        return [Webhook(provider_id=document.key, kind=event.key, at=event.at,
                        payload={"xml": event.artifact.content}, body=event.artifact.content,
                        headers={"Content-Type": event.artifact.mime})
                for event in self.network.notified(document) if event.artifact is not None]


def _formal_problem(original: Original, sender: str, recipients: list[str], size: int) -> str:
    """I controlli del punto di accesso (RFC 6109 §3.1.1); vuoto se passano."""
    if original.sender.lower() != sender.lower():
        return "Il mittente della busta non è quello dell'intestazione From"
    written = {address.lower() for address in original.addresses("To", "Cc")}
    if not recipients or {address.lower() for address in recipients} != written:
        return "I destinatari della busta non sono quelli delle intestazioni To e Cc"
    if original.addresses("Bcc"):
        return "L'intestazione Bcc non è ammessa"
    if size * len(recipients) > _MAX_BYTES:
        return "Il messaggio supera i 30 MB"
    return ""


def _files(original: Original) -> list[tuple[str, bytes]]:
    """Gli allegati; un archivio ZIP vale per i file che contiene."""
    found: list[tuple[str, bytes]] = []
    for part in original.message.walk():
        name, content = part.get_filename(), part.get_payload(decode=True)
        if not name or not isinstance(content, bytes):
            continue
        packed = _unzipped(content) if name.lower().endswith(".zip") else []
        found += packed or [(name, content)]
    return found


def _unzipped(content: bytes) -> list[tuple[str, bytes]]:
    """I file di un archivio; vuoto se non è un archivio o se è troppo grande
    per aprirlo qui: allora lo giudica la rete, che lo scarta."""
    if not zipfile.is_zipfile(io.BytesIO(content)):
        return []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        files = [entry for entry in archive.infolist() if not entry.is_dir()]
        if sum(entry.file_size for entry in files) > _MAX_BYTES * 10:
            return []
        return [(entry.filename, archive.read(entry)) for entry in files]
