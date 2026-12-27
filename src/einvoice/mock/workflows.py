"""I percorsi di una fattura, rete per rete.

Ogni paese consegna le fatture in uno di pochi modi, e in ognuno «inviata» vuol
dire una cosa diversa: per SdI è l'inizio di un'attesa che può durare giorni,
per KSeF la fattura *nasce* quando il sistema le assegna un numero, su Peppol
la consegna è un fatto fra due access point e l'esito del cliente è un
messaggio a parte, che può non arrivare mai.

Un :class:`Workflow` descrive uno di questi percorsi come lo descrivono le
fonti pubbliche: i passi, il nome che la rete dà a ciascuno, quanto ci mette, e
a quale stato normalizzato corrisponde. Sono dati, non codice: si leggono, si
confrontano, e :func:`workflow_for` sceglie quello che vale per un paese, un
formato e un destinatario.

**Cosa è simulato e cosa no.** I nomi degli stati e l'ordine dei passi sono
quelli pubblicati da ciascuna rete (la fonte è in :attr:`Workflow.reference`).
I *formati di filo* no: l'ambiente di mock non riproduce le API di KSeF, di
Chorus Pro o dell'ANAF, e non finge di farlo. Per SdI, i cui messaggi sono
definiti da uno schema pubblico, le ricevute sono generate in quella forma.

I tempi sono nominali — quello che succede di solito, o il termine di legge
dove ce n'è uno — e servono a far scorrere un orologio simulato in modo
credibile, non a promettere quanto ci metterà la rete vera.

**Cosa è stato verificato.** Ogni percorso dichiara in
:attr:`Workflow.verified_on` il giorno in cui i suoi stati sono stati
confrontati con la fonte: SdI con le specifiche tecniche 1.9, Peppol con le
liste di codici pubblicate da OpenPeppol, il reporting ungherese con lo schema
del NAV. Dove vale ``None`` il percorso è scritto dalla documentazione pubblica
della rete ma **non è stato riconfrontato**: i nomi degli stati vanno
controllati prima di farci affidamento. Guida operativa, non consulenza legale.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from ..countries import profile_for
from ..enums import NotificationType
from ..errors import ProviderConfigError
from ..transport.base import (
    STATUS_ACCEPTED,
    STATUS_DELIVERED,
    STATUS_ERROR,
    STATUS_NOT_DELIVERED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
)

__all__ = [
    "Step",
    "Workflow",
    "WORKFLOWS",
    "WORKFLOWS_VERIFIED_AS_OF",
    "SCENARIOS",
    "workflow_for",
    "workflows_by_country",
]

#: Il giorno dell'ultimo confronto con le fonti, per i percorsi che ne hanno
#: avuto uno (:attr:`Workflow.verified_on`).
WORKFLOWS_VERIFIED_AS_OF = date(2026, 12, 4)

#: Gli scenari, con lo stesso nome su ogni rete. Una rete che non prevede uno
#: scenario lo riporta al più vicino (:attr:`Workflow.fallbacks`): un esito del
#: cliente non esiste dove il cliente non risponde.
SCENARIOS: dict[str, str] = {
    "auto": "Ciò che la rete farebbe con questo documento",
    "delivered": "Consegnata al destinatario",
    "accepted": "Accettata dal destinatario o dall'autorità",
    "refused": "Rifiutata dal destinatario",
    "rejected": "Scartata dalla rete per un errore del documento",
    "not_delivered": "Recapito impossibile",
    "late_delivery": "Recapito fallito, poi riuscito",
    "deadline_passed": "Nessuna risposta del destinatario entro i termini",
    "paid": "Accettata e pagata",
    "cancelled": "Annullata dopo la registrazione",
    "duplicate": "Già trasmessa: rifiutata come duplicato",
    "unknown_recipient": "Il destinatario non esiste sulla rete",
    "stuck": "Presa in carico e mai elaborata",
    "error": "Il canale risponde con un errore",
    "timeout": "Il canale non risponde",
}

_MIN = timedelta(minutes=1)
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)


@dataclass(frozen=True)
class Step:
    """Un passo del percorso."""

    key: str
    status: str
    #: Il nome che la rete dà a questo stato.
    native: str
    message: str
    #: Tempo nominale dal passo precedente.
    after: timedelta = timedelta(0)
    notification: NotificationType | None = None
    positive: bool = True
    #: Il tipo di ricevuta che accompagna il passo, se la rete ne produce una.
    receipt: str | None = None


@dataclass(frozen=True)
class Workflow:
    key: str
    network: str
    title: str
    #: ``clearance`` (la fattura esiste quando l'autorità la convalida),
    #: ``interchange`` (va dal mittente al destinatario), ``portal`` (si
    #: deposita su un portale pubblico), ``reporting`` (i dati vanno al fisco,
    #: la fattura al cliente per altra via).
    model: str
    #: I formati che la rete vera accetta.
    formats: tuple[str, ...]
    steps: dict[str, Step]
    scenarios: dict[str, tuple[str, ...]]
    default: str = "delivered"
    fallbacks: dict[str, str] = field(default_factory=dict)
    #: Il formato nazionale che questo pacchetto NON produce, se la rete lo
    #: pretende: il mock accetta un documento EN 16931 al suo posto e lo dice.
    national_format: str | None = None
    reference: str = ""
    notes: str = ""
    #: Il giorno in cui gli stati sono stati confrontati con la fonte, o
    #: ``None`` se il percorso non è stato riconfrontato.
    verified_on: date | None = None

    def steps_for(self, scenario: str) -> tuple[Step, ...]:
        return tuple(self.steps[key] for key in self.scenarios[self.resolve(scenario)])

    def resolve(self, scenario: str, *, strict: bool = False) -> str:
        """Lo scenario che questa rete esegue per quello richiesto."""
        if scenario in self.scenarios:
            return scenario
        if scenario in ("auto", ""):
            return self.default
        if scenario not in SCENARIOS:
            raise ProviderConfigError(
                f"Scenario di mock sconosciuto: {scenario!r}. Disponibili: "
                f"{', '.join(SCENARIOS)}")
        if strict:
            raise ProviderConfigError(
                f"Lo scenario {scenario!r} non esiste sulla rete {self.key!r}. "
                f"Previsti: {', '.join(self.scenarios)}")
        return self.fallbacks.get(scenario, self.default)


def _steps(*steps: Step) -> dict[str, Step]:
    return {step.key: step for step in steps}


_N = NotificationType

_CHANNEL_ERROR = Step("ERR", STATUS_ERROR, "Errore del canale",
                      "Il canale ha risposto con un errore: il documento non è stato preso in carico.")
#: Scenari che ogni rete risolve allo stesso modo.
_COMMON_FALLBACKS = {"late_delivery": "delivered", "paid": "accepted", "cancelled": "delivered"}


def _sdi_b2b() -> Workflow:
    return Workflow(
        key="sdi.b2b", network="sdi", title="Sistema di Interscambio — fatture fra privati",
        model="clearance", formats=("fatturapa",),
        steps=_steps(
            Step("T0", STATUS_SUBMITTED, "Ricevuto dal SdI",
                 "Il file è stato ricevuto dal Sistema di Interscambio, che gli ha "
                 "assegnato un identificativo."),
            Step("NS", STATUS_REJECTED, "Ricevuta di scarto",
                 "Il file non ha superato i controlli: la fattura si considera non emessa.",
                 after=10 * _MIN, notification=_N.REJECTED, positive=False, receipt="NS"),
            Step("RC", STATUS_DELIVERED, "Ricevuta di consegna",
                 "La fattura è stata consegnata al destinatario.",
                 after=30 * _MIN, notification=_N.DELIVERED, receipt="RC"),
            Step("MC", STATUS_NOT_DELIVERED, "Ricevuta di impossibilità di recapito",
                 "Il recapito non è stato possibile: la fattura è emessa ed è a "
                 "disposizione del cliente nella sua area riservata.",
                 after=30 * _MIN, notification=_N.NOT_DELIVERED, receipt="MC"),
            Step("PEND", STATUS_PENDING, "In elaborazione",
                 "Il file è in elaborazione presso il Sistema di Interscambio."),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "delivered": ("T0", "RC"),
            "rejected": ("T0", "NS"),
            "not_delivered": ("T0", "MC"),
            "stuck": ("T0", "PEND"),
            "error": ("ERR",),
        },
        fallbacks={**_COMMON_FALLBACKS, "accepted": "delivered", "refused": "delivered",
                   "deadline_passed": "delivered", "paid": "delivered",
                   "duplicate": "rejected", "unknown_recipient": "rejected"},
        reference="Agenzia delle Entrate, specifiche tecniche 1.9, par. 1.5.7 e 1.6",
        verified_on=WORKFLOWS_VERIFIED_AS_OF,
        notes="Lo scarto arriva entro 5 giorni dalla ricezione. Fra privati il "
              "cliente non risponde: non esiste un esito di accettazione o di rifiuto.",
    )


def _sdi_pa() -> Workflow:
    return Workflow(
        key="sdi.pa", network="sdi",
        title="Sistema di Interscambio — fatture alla pubblica amministrazione",
        model="clearance", formats=("fatturapa",),
        steps=_steps(
            Step("T0", STATUS_SUBMITTED, "Ricevuto dal SdI",
                 "Il file è stato ricevuto dal Sistema di Interscambio."),
            Step("NS", STATUS_REJECTED, "Notifica di scarto",
                 "Il file non ha superato i controlli: la fattura si considera non emessa.",
                 after=10 * _MIN, notification=_N.REJECTED, positive=False, receipt="NS"),
            Step("RC", STATUS_DELIVERED, "Ricevuta di consegna",
                 "La fattura è stata consegnata all'ufficio destinatario.",
                 after=_HOUR, notification=_N.DELIVERED, receipt="RC"),
            Step("MC", STATUS_NOT_DELIVERED, "Notifica di mancata consegna",
                 "L'ufficio destinatario non è raggiungibile: SdI continua a tentare.",
                 after=_DAY, notification=_N.NOT_DELIVERED, receipt="MC"),
            Step("RC2", STATUS_DELIVERED, "Ricevuta di consegna",
                 "La fattura è stata consegnata dopo una prima mancata consegna.",
                 after=2 * _DAY, notification=_N.DELIVERED, receipt="RC"),
            Step("AT", STATUS_NOT_DELIVERED, "Attestazione di avvenuta trasmissione",
                 "SdI non è riuscito a recapitare la fattura entro i termini: "
                 "l'attestazione prova che è stata trasmessa.",
                 after=10 * _DAY, notification=_N.NOT_DELIVERED, receipt="AT"),
            Step("NE+", STATUS_ACCEPTED, "Notifica di esito: accettazione (EC01)",
                 "L'amministrazione ha accettato la fattura.",
                 after=3 * _DAY, notification=_N.OUTCOME, receipt="NE"),
            Step("NE-", STATUS_REJECTED, "Notifica di esito: rifiuto (EC02)",
                 "L'amministrazione ha rifiutato la fattura.",
                 after=3 * _DAY, notification=_N.OUTCOME, positive=False, receipt="NE"),
            Step("DT", STATUS_ACCEPTED, "Notifica di decorrenza termini",
                 "L'amministrazione non ha risposto entro 15 giorni: la fattura "
                 "prosegue come accettata.",
                 after=15 * _DAY, notification=_N.DEADLINE_PASSED, receipt="DT"),
            Step("PEND", STATUS_PENDING, "In elaborazione",
                 "Il file è in elaborazione presso il Sistema di Interscambio."),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "delivered": ("T0", "RC"),
            "accepted": ("T0", "RC", "NE+"),
            "refused": ("T0", "RC", "NE-"),
            "deadline_passed": ("T0", "RC", "DT"),
            "rejected": ("T0", "NS"),
            "not_delivered": ("T0", "MC", "AT"),
            "late_delivery": ("T0", "MC", "RC2", "DT"),
            "stuck": ("T0", "PEND"),
            "error": ("ERR",),
        },
        default="deadline_passed",
        fallbacks={"paid": "accepted", "cancelled": "delivered",
                   "duplicate": "rejected", "unknown_recipient": "rejected"},
        reference="DM 55/2013 e specifiche tecniche SdI (messaggi v1.1)",
        verified_on=WORKFLOWS_VERIFIED_AS_OF,
        notes="L'amministrazione ha 15 giorni per accettare o rifiutare; dopo, "
              "decorrono i termini. A una mancata consegna segue, entro 10 giorni, "
              "la consegna o l'attestazione di avvenuta trasmissione.",
    )


def _peppol() -> Workflow:
    return Workflow(
        key="peppol", network="peppol", title="Peppol — rete a quattro angoli",
        model="interchange", formats=("ubl", "cii"),
        steps=_steps(
            Step("C2", STATUS_SUBMITTED, "Accepted by sending access point (C2)",
                 "L'access point del mittente ha preso in carico il documento."),
            Step("SMP", STATUS_ERROR, "Participant not found (SMP lookup)",
                 "Il destinatario non è registrato sulla rete: il documento non parte."),
            Step("MLR-RE", STATUS_REJECTED, "Message Level Response: RE",
                 "L'access point del destinatario ha rifiutato il documento: non "
                 "rispetta le regole di validazione.",
                 after=5 * _MIN, notification=_N.REJECTED, positive=False, receipt="MLR"),
            Step("AS4", STATUS_DELIVERED, "Delivered to receiving access point (C3)",
                 "Il documento è stato consegnato all'access point del destinatario.",
                 after=5 * _MIN, notification=_N.DELIVERED),
            Step("RETRY", STATUS_NOT_DELIVERED, "Delivery failed, retrying",
                 "L'access point del destinatario non risponde: il mittente riprova.",
                 after=30 * _MIN, notification=_N.NOT_DELIVERED),
            Step("FAIL", STATUS_NOT_DELIVERED, "Delivery failed",
                 "Il recapito è fallito dopo tutti i tentativi.",
                 after=_DAY, notification=_N.NOT_DELIVERED),
            Step("IMR-AB", STATUS_DELIVERED, "Invoice Response: AB (acknowledged)",
                 "Il destinatario ha confermato di aver ricevuto la fattura.",
                 after=_HOUR, notification=_N.RECEIPT, receipt="IMR"),
            Step("IMR-AP", STATUS_ACCEPTED, "Invoice Response: AP (accepted)",
                 "Il destinatario ha accettato la fattura.",
                 after=2 * _DAY, notification=_N.CUSTOMER_OUTCOME, receipt="IMR"),
            Step("IMR-RE", STATUS_REJECTED, "Invoice Response: RE (rejected)",
                 "Il destinatario ha rifiutato la fattura.",
                 after=2 * _DAY, notification=_N.CUSTOMER_OUTCOME, positive=False,
                 receipt="IMR"),
            Step("IMR-PD", STATUS_ACCEPTED, "Invoice Response: PD (paid)",
                 "Il destinatario ha comunicato il pagamento.",
                 after=30 * _DAY, notification=_N.RECEIPT, receipt="IMR"),
            Step("PEND", STATUS_PENDING, "Queued at sending access point",
                 "Il documento è in coda presso l'access point del mittente."),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "delivered": ("C2", "AS4"),
            "accepted": ("C2", "AS4", "IMR-AB", "IMR-AP"),
            "refused": ("C2", "AS4", "IMR-AB", "IMR-RE"),
            "paid": ("C2", "AS4", "IMR-AB", "IMR-AP", "IMR-PD"),
            "rejected": ("C2", "MLR-RE"),
            "not_delivered": ("C2", "RETRY", "FAIL"),
            "late_delivery": ("C2", "RETRY", "AS4"),
            "unknown_recipient": ("SMP",),
            "stuck": ("C2", "PEND"),
            "error": ("ERR",),
        },
        fallbacks={"deadline_passed": "delivered", "cancelled": "delivered",
                   "duplicate": "delivered"},
        reference="Peppol BIS Billing 3.0, Message Level Response 3.0, Invoice Response 3.0",
        verified_on=WORKFLOWS_VERIFIED_AS_OF,
        notes="La consegna è fra access point. L'esito del destinatario "
              "(Invoice Response) è facoltativo: molti destinatari non lo mandano, "
              "e l'assenza non vuol dire rifiuto. La rete non riconosce i duplicati.",
    )


def _ksef() -> Workflow:
    return Workflow(
        key="ksef", network="ksef", title="KSeF — Krajowy System e-Faktur (Polonia)",
        # "ksef" è il renderer FA(3) del pacchetto (einvoice.formats.ksef).
        model="clearance", formats=("ksef",), national_format="KSeF FA(3) XML",
        steps=_steps(
            Step("SENT", STATUS_SUBMITTED, "Faktura przesłana",
                 "La fattura è stata inviata nella sessione: il sistema ha assegnato "
                 "un numero di riferimento."),
            Step("PROC", STATUS_PENDING, "W trakcie przetwarzania",
                 "KSeF sta verificando la fattura.", after=_MIN),
            Step("OK", STATUS_ACCEPTED, "Nadano numer KSeF",
                 "KSeF ha assegnato il numero alla fattura: da questo momento la "
                 "fattura è emessa ed è disponibile al cliente. La ricevuta "
                 "ufficiale (UPO) è scaricabile.",
                 after=2 * _MIN, notification=_N.OUTCOME, receipt="UPO"),
            Step("NOK", STATUS_REJECTED, "Faktura odrzucona",
                 "KSeF ha rifiutato la fattura: non è stata emessa.",
                 after=2 * _MIN, notification=_N.REJECTED, positive=False),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "accepted": ("SENT", "PROC", "OK"),
            "rejected": ("SENT", "PROC", "NOK"),
            "stuck": ("SENT", "PROC"),
            "error": ("ERR",),
        },
        default="accepted",
        fallbacks={**_COMMON_FALLBACKS, "delivered": "accepted", "refused": "accepted",
                   "not_delivered": "accepted", "late_delivery": "accepted",
                   "deadline_passed": "accepted", "cancelled": "accepted",
                   "duplicate": "rejected", "unknown_recipient": "rejected"},
        reference="Ministerstwo Finansów, documentazione pubblica di KSeF",
        notes="Modello a convalida: la fattura esiste quando KSeF le assegna il "
              "numero. Il cliente la riceve nel sistema e non risponde. KSeF accetta "
              "solo il formato nazionale FA(3): lo scrive il renderer 'ksef'.",
    )


def _chorus() -> Workflow:
    return Workflow(
        key="chorus", network="chorus",
        title="Chorus Pro — fatture alla pubblica amministrazione francese",
        model="portal", formats=("ubl", "cii"),
        steps=_steps(
            Step("DEPOSEE", STATUS_SUBMITTED, "Déposée",
                 "La fattura è stata depositata su Chorus Pro."),
            Step("FLUX-REJETE", STATUS_REJECTED, "Flux rejeté",
                 "Il flusso è stato rifiutato in ingresso: il documento non rispetta il formato.",
                 after=10 * _MIN, notification=_N.REJECTED, positive=False),
            Step("ACHEMINEMENT", STATUS_PENDING, "En cours d'acheminement",
                 "Chorus Pro sta instradando la fattura verso il servizio destinatario.",
                 after=10 * _MIN),
            Step("A-RECYCLER", STATUS_NOT_DELIVERED, "À recycler",
                 "Il destinatario indicato non può ricevere questa fattura: vanno "
                 "corretti i dati di instradamento.",
                 after=_DAY, notification=_N.NOT_DELIVERED),
            Step("MISE-A-DISPOSITION", STATUS_DELIVERED, "Mise à disposition du destinataire",
                 "La fattura è a disposizione del servizio destinatario.",
                 after=_HOUR, notification=_N.DELIVERED),
            Step("REJETEE", STATUS_REJECTED, "Rejetée",
                 "Il servizio destinatario ha rifiutato la fattura.",
                 after=3 * _DAY, notification=_N.CUSTOMER_OUTCOME, positive=False),
            Step("SERVICE-FAIT", STATUS_ACCEPTED, "Service fait",
                 "Il destinatario ha attestato la prestazione.",
                 after=5 * _DAY, notification=_N.CUSTOMER_OUTCOME),
            Step("MANDATEE", STATUS_ACCEPTED, "Mandatée",
                 "Il pagamento è stato ordinato.", after=5 * _DAY, notification=_N.RECEIPT),
            Step("MISE-EN-PAIEMENT", STATUS_ACCEPTED, "Mise en paiement",
                 "Il pagamento è stato disposto.", after=5 * _DAY, notification=_N.RECEIPT),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "delivered": ("DEPOSEE", "ACHEMINEMENT", "MISE-A-DISPOSITION"),
            "accepted": ("DEPOSEE", "ACHEMINEMENT", "MISE-A-DISPOSITION", "SERVICE-FAIT"),
            "paid": ("DEPOSEE", "ACHEMINEMENT", "MISE-A-DISPOSITION", "SERVICE-FAIT",
                     "MANDATEE", "MISE-EN-PAIEMENT"),
            "refused": ("DEPOSEE", "ACHEMINEMENT", "MISE-A-DISPOSITION", "REJETEE"),
            "rejected": ("DEPOSEE", "FLUX-REJETE"),
            "not_delivered": ("DEPOSEE", "ACHEMINEMENT", "A-RECYCLER"),
            "stuck": ("DEPOSEE", "ACHEMINEMENT"),
            "error": ("ERR",),
        },
        fallbacks={"late_delivery": "delivered", "deadline_passed": "delivered",
                   "cancelled": "refused", "duplicate": "rejected",
                   "unknown_recipient": "not_delivered"},
        reference="AIFE, documentazione pubblica di Chorus Pro (statuts de la facture)",
        notes="Il destinatario è individuato dal SIRET e, dove richiesto, dal codice "
              "servizio e dal numero d'impegno: senza, la fattura torna «à recycler».",
    )


def _fr_pdp() -> Workflow:
    return Workflow(
        key="fr.pdp", network="chorus",
        title="Francia — fatturazione elettronica fra imprese (piattaforme agréées)",
        model="interchange", formats=("ubl", "cii"),
        steps=_steps(
            Step("200", STATUS_SUBMITTED, "Déposée",
                 "La fattura è stata depositata sulla piattaforma del mittente."),
            Step("213", STATUS_REJECTED, "Rejetée",
                 "La piattaforma ha rifiutato la fattura: non supera i controlli.",
                 after=5 * _MIN, notification=_N.REJECTED, positive=False),
            Step("201", STATUS_PENDING, "Émise par la plateforme",
                 "La piattaforma del mittente ha emesso la fattura verso quella del destinatario.",
                 after=5 * _MIN),
            Step("202", STATUS_PENDING, "Reçue par la plateforme",
                 "La piattaforma del destinatario ha ricevuto la fattura.", after=5 * _MIN),
            Step("203", STATUS_DELIVERED, "Mise à disposition",
                 "La fattura è a disposizione del destinatario.",
                 after=10 * _MIN, notification=_N.DELIVERED),
            Step("204", STATUS_DELIVERED, "Prise en charge",
                 "Il destinatario ha preso in carico la fattura.",
                 after=_DAY, notification=_N.RECEIPT),
            Step("205", STATUS_ACCEPTED, "Approuvée",
                 "Il destinatario ha approvato la fattura.",
                 after=3 * _DAY, notification=_N.CUSTOMER_OUTCOME),
            Step("210", STATUS_REJECTED, "Refusée",
                 "Il destinatario ha rifiutato la fattura.",
                 after=3 * _DAY, notification=_N.CUSTOMER_OUTCOME, positive=False),
            Step("211", STATUS_ACCEPTED, "Paiement transmis",
                 "Il destinatario ha trasmesso il pagamento.",
                 after=20 * _DAY, notification=_N.RECEIPT),
            Step("212", STATUS_ACCEPTED, "Encaissée",
                 "Il mittente ha registrato l'incasso.", after=2 * _DAY, notification=_N.RECEIPT),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "delivered": ("200", "201", "202", "203"),
            "accepted": ("200", "201", "202", "203", "204", "205"),
            "paid": ("200", "201", "202", "203", "204", "205", "211", "212"),
            "refused": ("200", "201", "202", "203", "204", "210"),
            "rejected": ("200", "213"),
            "stuck": ("200", "201"),
            "error": ("ERR",),
        },
        fallbacks={"late_delivery": "delivered", "deadline_passed": "delivered",
                   "cancelled": "refused", "not_delivered": "rejected",
                   "duplicate": "rejected", "unknown_recipient": "rejected"},
        reference="DGFiP/AIFE, specifiche esterne della riforma e norma AFNOR XP Z12-012 "
                  "(ciclo di vita della fattura)",
        notes="Riforma in vigore dal 1° settembre 2026. Quattro stati sono "
              "obbligatori e vanno trasmessi all'amministrazione: déposée, rejetée, "
              "refusée, encaissée. I codici sono quelli del ciclo di vita.",
    )


def _face() -> Workflow:
    return Workflow(
        key="face", network="facturae",
        title="FACe — fatture alla pubblica amministrazione spagnola",
        model="portal", formats=("facturae",), national_format="Facturae 3.2.x XML",
        steps=_steps(
            Step("1200", STATUS_SUBMITTED, "Registrada",
                 "La fattura è stata registrata nel registro elettronico."),
            Step("RECHAZO", STATUS_REJECTED, "Rechazada en el registro",
                 "FACe ha rifiutato la fattura in ingresso: il file non è valido.",
                 after=5 * _MIN, notification=_N.REJECTED, positive=False),
            Step("1300", STATUS_DELIVERED, "Registrada en RCF",
                 "La fattura è nel registro contabile dell'ufficio destinatario.",
                 after=_DAY, notification=_N.DELIVERED),
            Step("2400", STATUS_ACCEPTED, "Contabilizada la obligación de pago",
                 "L'ufficio ha riconosciuto l'obbligo di pagamento.",
                 after=10 * _DAY, notification=_N.CUSTOMER_OUTCOME),
            Step("2500", STATUS_ACCEPTED, "Pagada",
                 "La fattura è stata pagata.", after=20 * _DAY, notification=_N.RECEIPT),
            Step("2600", STATUS_REJECTED, "Rechazada",
                 "L'ufficio destinatario ha rifiutato la fattura.",
                 after=5 * _DAY, notification=_N.CUSTOMER_OUTCOME, positive=False),
            Step("3100", STATUS_REJECTED, "Anulada",
                 "La fattura è stata annullata su richiesta del fornitore.",
                 after=2 * _DAY, notification=_N.CUSTOMER_OUTCOME, positive=False),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "delivered": ("1200", "1300"),
            "accepted": ("1200", "1300", "2400"),
            "paid": ("1200", "1300", "2400", "2500"),
            "refused": ("1200", "1300", "2600"),
            "cancelled": ("1200", "1300", "3100"),
            "rejected": ("RECHAZO",),
            "stuck": ("1200",),
            "error": ("ERR",),
        },
        fallbacks={"late_delivery": "delivered", "deadline_passed": "delivered",
                   "not_delivered": "rejected", "duplicate": "rejected",
                   "unknown_recipient": "rejected"},
        reference="Gobierno de España, documentazione pubblica di FACe (estados de la factura)",
        notes="Vuole una Facturae firmata: la scrive il renderer 'facturae' e la firma einvoice.xades. "
              "L'ufficio destinatario è individuato dai codici DIR3.",
    )


def _efactura() -> Workflow:
    return Workflow(
        key="efactura", network="efactura", title="RO e-Factura — ANAF (Romania)",
        model="clearance", formats=("ubl",),
        steps=_steps(
            Step("UPLOAD", STATUS_SUBMITTED, "Încărcată",
                 "Il file è stato caricato: il sistema ha restituito l'indice di caricamento."),
            Step("PRELUCRARE", STATUS_PENDING, "în prelucrare",
                 "Il file è in elaborazione.", after=_MIN),
            Step("OK", STATUS_ACCEPTED, "ok",
                 "La fattura è stata convalidata e sigillata dal Ministero delle "
                 "Finanze: è a disposizione del cliente nel suo spazio privato.",
                 after=5 * _MIN, notification=_N.OUTCOME),
            Step("NOK", STATUS_REJECTED, "nok",
                 "La fattura non ha superato la validazione: non è stata emessa.",
                 after=5 * _MIN, notification=_N.REJECTED, positive=False),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "accepted": ("UPLOAD", "PRELUCRARE", "OK"),
            "rejected": ("UPLOAD", "PRELUCRARE", "NOK"),
            "stuck": ("UPLOAD", "PRELUCRARE"),
            "error": ("ERR",),
        },
        default="accepted",
        fallbacks={"delivered": "accepted", "refused": "accepted", "paid": "accepted",
                   "not_delivered": "accepted", "late_delivery": "accepted",
                   "deadline_passed": "accepted", "cancelled": "accepted",
                   "duplicate": "accepted", "unknown_recipient": "rejected"},
        reference="ANAF, documentazione pubblica del sistema RO e-Factura",
        notes="La fattura va trasmessa entro 5 giorni lavorativi dall'emissione. "
              "Il documento è UBL con la CIUS-RO.",
    )


def _mydata() -> Workflow:
    return Workflow(
        key="mydata", network="mydata", title="myDATA — AADE (Grecia)",
        model="reporting", formats=("mydata",), national_format="myDATA XML",
        steps=_steps(
            Step("SUBMIT", STATUS_SUBMITTED, "Submitted",
                 "I dati del documento sono stati trasmessi."),
            Step("SUCCESS", STATUS_ACCEPTED, "Success",
                 "I dati sono stati registrati: il sistema ha assegnato il MARK e l'UID.",
                 after=_MIN, notification=_N.OUTCOME),
            Step("VALIDATION", STATUS_REJECTED, "ValidationError",
                 "I dati non hanno superato la validazione.",
                 after=_MIN, notification=_N.REJECTED, positive=False),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "accepted": ("SUBMIT", "SUCCESS"),
            "rejected": ("SUBMIT", "VALIDATION"),
            "stuck": ("SUBMIT",),
            "error": ("ERR",),
        },
        default="accepted",
        fallbacks={"delivered": "accepted", "refused": "accepted", "paid": "accepted",
                   "not_delivered": "accepted", "late_delivery": "accepted",
                   "deadline_passed": "accepted", "cancelled": "accepted",
                   "duplicate": "rejected", "unknown_recipient": "rejected"},
        reference="AADE, documentazione pubblica di myDATA",
        notes="È una trasmissione di dati al fisco, non la consegna della fattura: "
              "il documento arriva al cliente per altra via. myDATA ha un proprio "
              "schema, che questo pacchetto non produce.",
    )


def _rtir() -> Workflow:
    return Workflow(
        key="rtir", network="rtir", title="NAV Online Számla — reporting in tempo reale (Ungheria)",
        model="reporting", formats=("nav",), national_format="NAV Online Számla XML",
        steps=_steps(
            Step("RECEIVED", STATUS_SUBMITTED, "RECEIVED",
                 "I dati della fattura sono stati ricevuti: il sistema ha assegnato "
                 "un identificativo di transazione."),
            Step("PROCESSING", STATUS_PENDING, "PROCESSING",
                 "I dati sono in elaborazione.", after=_MIN),
            Step("SAVED", STATUS_PENDING, "SAVED",
                 "I dati sono stati salvati e sono in validazione.", after=_MIN),
            Step("DONE", STATUS_ACCEPTED, "DONE",
                 "I dati sono stati elaborati e accettati.",
                 after=_MIN, notification=_N.OUTCOME),
            Step("ABORTED", STATUS_REJECTED, "ABORTED",
                 "L'elaborazione è stata interrotta: i dati contengono un errore bloccante.",
                 after=_MIN, notification=_N.REJECTED, positive=False),
            _CHANNEL_ERROR,
        ),
        scenarios={
            "accepted": ("RECEIVED", "PROCESSING", "SAVED", "DONE"),
            "rejected": ("RECEIVED", "PROCESSING", "ABORTED"),
            "stuck": ("RECEIVED", "PROCESSING"),
            "error": ("ERR",),
        },
        default="accepted",
        fallbacks={"delivered": "accepted", "refused": "accepted", "paid": "accepted",
                   "not_delivered": "accepted", "late_delivery": "accepted",
                   "deadline_passed": "accepted", "cancelled": "accepted",
                   "duplicate": "rejected", "unknown_recipient": "rejected"},
        reference="NAV, documentazione pubblica di Online Számla",
        verified_on=WORKFLOWS_VERIFIED_AS_OF,
        notes="È un obbligo di comunicazione, non un canale di consegna: la fattura "
              "si manda al cliente per altra via. Il sistema ha un proprio schema, "
              "che questo pacchetto non produce.",
    )


WORKFLOWS: dict[str, Workflow] = {
    w.key: w for w in (
        _sdi_b2b(), _sdi_pa(), _peppol(), _ksef(), _chorus(), _fr_pdp(), _face(),
        _efactura(), _mydata(), _rtir(),
    )
}

#: La rete del paese → il percorso per un destinatario privato / pubblico.
_BY_NETWORK: dict[str, tuple[str, str]] = {
    "sdi": ("sdi.b2b", "sdi.pa"),
    "peppol": ("peppol", "peppol"),
    "ksef": ("ksef", "ksef"),
    "chorus": ("fr.pdp", "chorus"),
    # La Spagna impone Facturae solo verso la pubblica amministrazione.
    "facturae": ("peppol", "face"),
    "efactura": ("efactura", "efactura"),
    "mydata": ("mydata", "mydata"),
    "rtir": ("rtir", "rtir"),
    "none": ("peppol", "peppol"),
}


#: I formati che una rete sola accetta: il documento dice da sé dove va, anche quando il
#: paese non si sa o avrebbe un'altra strada.
_ONLY_THERE = {"facturae": "face", "ksef": "ksef"}


def workflow_for(country_code: str | None, *, b2g: bool = False,
                 standard: str | None = None) -> Workflow:
    """Il percorso che fa una fattura emessa in ``country_code``.

    ``b2g`` sceglie il canale verso la pubblica amministrazione, dove il paese
    ne ha uno diverso. ``standard`` è il formato del documento: un venditore
    italiano che manda un UBL non sta usando SdI ma Peppol, ed è il formato a
    dirlo. Un Facturae va a FACe e un FA(3) a KSeF, da qualunque paese.

    Un paese senza profilo usa Peppol, che è ciò che farebbe davvero.
    """
    profile = profile_for(country_code)
    network = profile.regime.network if profile.code else "peppol"
    pair = _BY_NETWORK.get(network, _BY_NETWORK["peppol"])
    key = pair[1] if b2g else pair[0]
    standard = (standard or "").lower()
    if network == "sdi":
        if standard in ("ubl", "cii"):
            key = "peppol"
    elif standard == "fatturapa":
        # Un FatturaPA va a SdI chiunque lo emetta (un rappresentante fiscale,
        # un'autofattura con cedente estero).
        key = "sdi.pa" if b2g else "sdi.b2b"
    return WORKFLOWS[_ONLY_THERE.get(standard, key)]


def workflows_by_country() -> dict[str, dict[str, str]]:
    """Per ogni paese con un profilo, il percorso B2B e quello B2G."""
    from ..countries import supported_countries

    return {
        code: {"b2b": workflow_for(code).key, "b2g": workflow_for(code, b2g=True).key}
        for code in supported_countries()
    }
