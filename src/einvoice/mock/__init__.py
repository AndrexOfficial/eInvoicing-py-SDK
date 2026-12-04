"""Un ambiente di prova che si comporta come le reti vere.

Tre pezzi, usabili insieme o da soli:

* :class:`MockEnvironment` — la rete simulata: applica le regole del paese,
  segue il percorso della sua rete, restituisce le ricevute.
  :meth:`~MockEnvironment.simulate` fa il giro completo in una chiamata.
* :class:`MockTransport` — lo stesso ambiente dietro l'interfaccia di ogni
  canale: ``get_transport("mock")``. Il codice di produzione si prova senza
  cambiarlo.
* :class:`MockRegister` — un registratore di cassa simulato: scontrini, resi,
  annulli, chiusura giornaliera.

Più gli strumenti che l'ambiente usa e che servono anche da soli:
:func:`check_sdi_file` rifà sul file i controlli del Sistema di Interscambio
coi codici ufficiali, :func:`build_receipt` produce le ricevute SdI nella forma
degli schemi, :func:`workflow_for` dice quale percorso fa una fattura in un
paese.

Nessuna dipendenza, nessuna connessione. Vedi ``docs/MOCK.md``.
"""
from .environment import (
    MockClock,
    MockEnvironment,
    MockRun,
    MockSubmission,
    default_environment,
    is_mock_id,
)
from .model import Finding, MockArtifact, MockEvent
from .register import REGISTER_FAULTS, MockRegister, RegisterClosure
from .rules import EnDocument, check_en16931, check_network_rules, read_en16931
from .sdi import (
    MOCK_NOTE,
    SdiFile,
    SdiRegistry,
    build_receipt,
    check_sdi_file,
    receipt_filename,
    sdi_identifier,
)
from .transport import MockTransport
from .workflows import (
    SCENARIOS,
    WORKFLOWS,
    WORKFLOWS_VERIFIED_AS_OF,
    Step,
    Workflow,
    workflow_for,
    workflows_by_country,
)

__all__ = [
    "MockEnvironment", "MockClock", "MockRun", "MockSubmission", "MockTransport",
    "MockRegister", "RegisterClosure", "REGISTER_FAULTS",
    "Finding", "MockArtifact", "MockEvent",
    "default_environment", "is_mock_id",
    "check_sdi_file", "build_receipt", "receipt_filename", "sdi_identifier",
    "SdiFile", "SdiRegistry", "MOCK_NOTE",
    "check_en16931", "check_network_rules", "read_en16931", "EnDocument",
    "SCENARIOS", "WORKFLOWS", "WORKFLOWS_VERIFIED_AS_OF", "Step", "Workflow",
    "workflow_for", "workflows_by_country",
]
