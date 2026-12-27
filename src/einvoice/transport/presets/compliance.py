"""Suite di compliance fiscale in più paesi.

Ogni fatto si legge sulla pagina scritta accanto, aperta il 2026-12-26. Dal 1°
settembre 2026 in Francia le fatture fra imprese passano dalle *plateformes
agréées* (PA, prima PDP): chi lo è lo dice nella nota.
"""
from __future__ import annotations

from functools import partial

from .model import (
    AccessCheck,
    DocumentLookup,
    EvidenceCalls,
    IdempotencyKey,
    InboxCalls,
    ProviderPreset,
    RateLimit,
    ResponseCalls,
    _hub,
    _sandbox,
)

#: Il giorno in cui sono state lette le pagine citate qui.
_READ = "2026-12-26"
_tested = partial(_sandbox, verified_on=_READ)

_SOVOS = "https://docs.sovos.com/en/e-invoicing"
_AVALARA = "https://developer.avalara.com/products/e-invoicing"
_VERTEX_MESSAGING = "https://connect.ecosio.com/reference/vertex-messaging-api"
_FONOA = "https://docs.fonoa.com/reference"
_SAPHETY = "https://dcn-solution.saphety.com/Dcn.Sandbox.Client/assets/api-docs"
_TUNGSTEN = ("https://docshield.tungstenautomation.com/eInvoiceNetwork/en_US/print/"
             "TungsteneInvoiceNetworkSupplierConnectImplementationGuide_EN.pdf")
_COUPA = ("https://docs.coupa.com/en/supplier-documentation/coupa-for-suppliers/"
          "the-coupa-supplier-portal-or-csp/features-and-processes-in-the-coupa-supplier-portal/"
          "invoices/cxml-invoices")
_ESKER = "https://doc.esker.com/eskerondemand/cv_ly/en/manager/Content"
_ESKER_FLOWS = "/api/frb2b/flow-service/v1/flows"
_DOCAPOSTE_REFORM = ("https://www.docaposte.com/blog/article/"
                     "docaposte-au-service-de-vos-projets-de-facturation-electronique")
_GENERIX_PA = "https://www.generixgroup.com/fr/communiques-de-presse/immatriculation-pa"
_IOPOLE = "https://docs.iopole.com/docs/iopole-api"
_MAILEVA = "https://www.maileva.com/catalogue-api"
_SMARTBILL = "https://api.smartbill.ro/"

#: Come si scrive una fattura fra imprese francesi. Le regole sono quelle di FNFE-MPE
#: (https://github.com/fnfempe/France_RFE), e valgono presso ogni plateforme agréée.
_FRENCH_FILE = ("Una fattura fra imprese francesi si scrive con get_renderer('ubl', "
                "customization='urn:cen.eu:en16931:2017', process='B1', notes={'PMT': '…', 'PMD': '…', 'AAB': '…'}): "
                "process è il «cadre de facturation» (B1 per i beni, S1 per i servizi, M1 per tutti e due). Una nota "
                "di credito nomina in references la fattura che corregge, con numero e data; una nota di debito non è "
                "ammessa. Servono anche il SIREN di chi vende in registration_number e i due indirizzi elettronici in "
                "endpoint_id, con endpoint_scheme='0225'")

#: Gli stati di una fattura presso Iopole, quelli della riforma francese. ``CANCELLED``
#: resta fuori: annulla chi ha emesso, e non è un esito.
_IOPOLE_STATES = {
    "SUBMITTED": "pending", "ISSUED": "pending", "RECEIVED": "pending",
    "MADE_AVAILABLE": "delivered", "IN_HAND": "delivered", "DISPUTED": "delivered",
    "SUSPENDED": "delivered", "COMPLETED": "delivered",
    "APPROVED": "accepted", "PARTIALLY_APPROVED": "accepted",
    "PAYMENT_SENT": "accepted", "PAYMENT_RECEIVED": "accepted",
    "REFUSED": "rejected", "REJECTED": "rejected", "UNACCEPTABLE": "rejected",
}

#: Che cosa ha fatto Esker di un flusso, poi i codici della riforma francese. Un ``200`` col motivo
#: ``NON_TRANSMISE`` è una fattura che nessuna piattaforma riceve per il cliente: gli va mandata in altro modo.
_ESKER_STATES = {word: status for status, words in (
    ("submitted", "Ok 200"), ("pending", "Pending 201 202"), ("not_delivered", "200/NON_TRANSMISE"),
    ("delivered", "203 204 207 208 209"), ("accepted", "205 206 211 212"),
    ("rejected", "Error 210 213 501")) for word in words.split()}

#: Le parole di Maileva: quelle dell'invio e del suo destinatario (``ACCEPTED`` è «il sera
#: traité»), poi quelle di chi consegna, che sono le piattaforme, Chorus Pro, il portale con le
#: sue e-mail e la posta. ``COMPLIANT_NOT_INTEGRATED`` resta fuori: la pagina non la spiega.
_DOCAPOSTE_STATES = {word: status for status, words in (
    ("pending", "DRAFT PENDING ACCEPTED"), ("submitted", "PROCESSED"),
    ("rejected", "REJECTED SENDING_REJECTED PROCESSED_WITH_ERRORS"),
    ("pending", "DEPOSITED SENT RECEIVED"), ("delivered", "ACKNOWLEDGE IN_PROCESS UNDER_QUERY ON_HOLD COMPLETED"),
    ("accepted", "APPROVED CONDITIONNALY_ACCEPTED PAYMENT_SENT PAID"), ("rejected", "PA_REJECTED REFUSED"),
    ("pending", "IN_TRANSIT"),
    ("delivered", "VALIDATED_1 VALIDATED_2 VALIDATION_1_TIMEOUT VALIDATION_2_TIMEOUT ASSOCIATED 1_ACKNOWLEDGE "
                  "2_ACKNOWLEDGE MOE_ACKNOWLEDGE MOA_ACKNOWLEDGE SUPPLIER_ACKNOWLEDGE IN_PROCESS_MOE "
                  "IN_PROCESS_MOA TRANSITED_MOE TRANSITED_MOA SENT_TO_MOA COMPLEMENT_REQUEST"),
    ("accepted", "COMPLETED_SERVICE MANDATED ACCOUNTANT_ACKNOWLEDGE ACCOUNTED IN_PAYMENT"),
    ("rejected", "REJECTED_BY_ORDERING_OFFICER REJECTED_BY_ORDERING_OFFICER_ROUT_ERR REFUSED_1 REFUSED_1_ROUT_ERR "
                 "REFUSED_2 REFUSED_2_ROUT_ERR REFUSED_BY_MOE REFUSED_BY_MOE_ROUT_ERR REFUSED_BY_MOA "
                 "REFUSED_BY_MOA_ROUT_ERR REFUSED_BY_SUPPLIER NOT_COMPLIANT_NOT_INTEGRATED"),
    ("submitted", "REQUEST"), ("pending", "DEFERRED SOFT_BOUNCE"),
    ("delivered", "DELIVERED UNIQUE_OPENED OPENED UNIQUE_PROXY_OPEN PROXY_OPEN CLICK VIEWED DOWNLOADED SPAM "
                  "UNSUBSCRIBED"),
    ("not_delivered", "INVALID_EMAIL BLOCKED HARD_BOUNCE ERROR PND")) for word in words.split()}

#: I codici di Sovos (``SCICloudStatusCode``) col loro paese, perché lo stesso numero cambia significato da uno
#: all'altro. In Italia l'esito lo dice la notifica di SdI, e il 203 da solo resta in attesa: ne accompagna più
#: d'una. ``FR-400/REJ`` respinge solo i dati per il fisco: la fattura l'ha avuta chi compra.
_SOVOS_STATES = {f"{country}-{word}": status for country, status, words in (
    ("DE", "pending", "100 101 102 103 104 105 106 500 501 502 503 504 505"),
    ("DE", "delivered", "204 241"), ("DE", "rejected", "400 401"), ("DE", "not_delivered", "506"),
    ("FR", "pending", "100 101 102 103 104 105 106 200 204 214 229 400/REJ 500 501 502 503 504 505 506"),
    ("FR", "not_delivered", "102/NON_TRANSMISE"), ("FR", "delivered", "206 215 216 218 219 221"),
    ("FR", "accepted", "203 213 217 220"), ("FR", "rejected", "400 401 405 409"),
    ("IT", "pending", "100 101 102 103 104 105 106 200 203 204 500 501"), ("IT", "delivered", "RicevutaConsegna"),
    ("IT", "not_delivered", "NotificaMancataConsegna AttestazioneTrasmissioneFattura"),
    ("IT", "accepted", "NotificaDecorrenzaTermini NotificaEsito/AP"),
    ("IT", "rejected", "NotificaScarto NotificaEsito/RE 400 401 404 405"), ("IT", "error", "503"),
) for word in words.split()}

#: Gli stati con cui, in Francia, si risponde a una fattura; i motivi sono quelli della norma XP Z12-012.
_FRENCH_ANSWERS = {"acknowledged": "204", "in_process": "204", "under_query": "208", "disputed": "207",
                   "accepted": "205", "partly_accepted": "206", "refused": "210", "paid": "211", "collected": "212"}
_FRENCH_EXPLAINED = ("under_query", "disputed", "partly_accepted", "refused")

PRESETS: dict[str, ProviderPreset] = {
    "edicom": _hub(
        "edicom", "EDICOM", "global", kind="compliance_suite", docs_verified_on=_READ,
        docs="https://edicomgroup.com/electronic-invoicing", supports=("send", "status", "receive"),
        notes="Forte in Spagna, Italia e America Latina; gestisce anche i formati nazionali. "
              "L'integrazione la fa EDICOM («fully managed, end-to-end service») con la piattaforma "
              "EDICOMiPaaS, che si collega via AS2, AS4, SFTP e API. Il manuale dell'API "
              "(https://ipaas-docs.edicomgroup.com/) il 2026-12-26 dava 404, e un contratto pubblico non "
              "c'è: base_url, accesso e percorsi arrivano col progetto. A chi collega Dynamics 365 EDICOM "
              "dà un service ID, un codice di gruppo e un token (https://learn.microsoft.com/en-us/"
              "dynamics365/finance/localizations/global/e-invoicing-isv-connector).",
        setup_flags=("contract",),
        sandbox=_tested(
            "private", access="request", source="https://edicomgroup.com/ipaas-integration-platform",
            notes="Ogni collegamento si valida in un ambiente di prova prima della produzione, "
                  "dentro il progetto: «validate every connection in testing environments».")),
    "sovos": _hub(
        "sovos", "Sovos", "global", kind="compliance_suite", base_url="https://api.sovos.com",
        creds=("client_id", "client_secret", "company_id"),
        docs=f"{_SOVOS}/indirect-tax-api/connect-to-sovos", docs_verified_on=_READ, endpoints_verified=True,
        supports=("send", "status", "receive", "notify"), notifications="both",
        extra={"auth_scheme": "oauth2", "token_path": "/oauth/token", "token_auth": "basic",
               "status_map": _SOVOS_STATES},
        webhook_docs_url=f"{_SOVOS}/indirect-tax-api/how-indirect-tax-api-works/"
                         "using-webhooks-for-event-notifications",
        service_status_url="https://status.sovos.com/",
        document_states_url=f"{_SOVOS}/compliance-network-implementation-guide/response-handling/"
                            "sovos-application-responses-and-status-codes",
        idempotency=IdempotencyKey(
            header="x-idempotency-Key", repeated="same", verified_on=_READ,
            source=f"{_SOVOS}/indirect-tax-api/how-indirect-tax-api-works/idempotent-requests"),
        responses=ResponseCalls(
            path="/v1/documents", words=_FRENCH_ANSWERS, reason_for=_FRENCH_EXPLAINED, verified_on=_READ,
            source=f"{_SOVOS}/compliance-network-implementation-guide/france/lifecycles/submit-lifecycle-statuses"),
        notes="Una sola API, la «Indirect Tax API», per molti paesi. Una fattura già scritta la prende per la "
              "Germania (UBL Peppol BIS, XRechnung in UBL o in CII), la Francia (UBL o CII, EN 16931 o "
              "EXTENDED-CTC-FR) e l'Italia (FatturaPA); agli altri paesi chiede il suo formato, che il pacchetto non "
              "scrive. Il paese è quello con cui comincia company_id (DE…, FR…, IT…), o extra['country'], e il file "
              "si scrive col renderer di quel paese. extra['erp_system_id'] è il gestionale configurato presso "
              "Sovos, extra['inbound_erp_system_id'] quello di ciò che arriva: se Sovos non ha collegato gli eventi "
              "al gestionale, le notifiche non ci sono. Gli esiti si leggono lì; restano sette giorni, uno se "
              "qualcuno le segna come lette. In Germania la consegna passa da Peppol. "
              f"{_FRENCH_FILE}. In Francia si risponde anche a una fattura, col codice del motivo (DOUBLON): chi "
              "rifiuta o sospende lo spiega in note, e quando la notifica è scaduta il file si passa a respond_to. "
              "In Italia firma Sovos, e la guida nomina un'operazione "
              "«IssueLegal» senza dire dove si scrive: prima della produzione si prova in UAT. Una richiesta arriva "
              "a 5 MB, e il file ci sta scritto due volte in Base64: ne può pesare circa 2,8.",
        setup_flags=("contract", "oauth2"),
        rate_limits=tuple(
            RateLimit(requests=requests, per="hour", scope=f"in prova, per sviluppatore, {what}",
                      source=f"{_SOVOS}/indirect-tax-api/how-indirect-tax-api-works/api-limits",
                      verified_on=_READ)
            for requests, what in ((50, "accesso"), (1_000, "documenti"), (600, "notifiche"))),
        sandbox=_tested(
            "public", url="https://api-test.sovos.com", access="request",
            source=f"{_SOVOS}/indirect-tax-api/connect-to-sovos",
            signup_url="https://account-test.sovos.com/registration",
            notes="La registrazione è libera ma da sola non basta: «does not give you access to "
                  "products», e l'organizzazione la crea Sovos.")),
    "avalara": _hub(
        "avalara", "Avalara E-Invoicing", "global", kind="compliance_suite",
        base_url="https://api.avalara.com/einvoicing", auth_url="https://identity.avalara.com",
        creds=("client_id", "client_secret", "country_code", "country_mandate"),
        docs=f"{_AVALARA}/api/", docs_verified_on=_READ, endpoints_verified=True,
        supports=("send", "status", "receive", "notify"),
        extra={"auth_scheme": "oauth2", "token_path": "/connect/token",
               "headers": {"avalara-version": "1.6"},
               "upload_path": "/documents",
               "status_path": "/documents/{id}/status?$include=availableMediaTypes,errorAnalysis",
               "body_format": "multipart", "content_field": "data",
               "filename_field": "", "company_field": "",
               "document_types": {"invoice": "ubl-invoice", "credit_note": "ubl-creditnote"},
               "extra_fields": {"metadata": {
                   "workflowId": "partner-einvoicing", "dataFormat": "{document_type}",
                   "dataFormatVersion": "2.1", "countryCode": "{country_code}",
                   "countryMandate": "{country_mandate}"}},
               "status_field": "status", "message_field": "events.message",
               # Le ultime tre sono d'esempio in GET /mandates: chi le usa cambia col paese.
               "status_map": {"Pending": "pending", "Complete": "delivered", "Error": "rejected",
                              "Taken Charge": "delivered", "Approved": "accepted", "Fully Paid": "accepted"},
               # Il nome dell'evento non conta: l'avviso pubblicato porta «statusChange», e ci si
               # abbona a «document.complete», «document.error» e agli stati dell'obbligo.
               "notification_match": {"items.0.message.flow": "out"},
               "notification_status_field": "items.0.message.status",
               "notification_id_field": "items.0.message.id"},
        notes="Riceve una UBL e la converte per il paese. country_code e country_mandate dicono "
              "quale obbligo si applica (GB e GB-B2B-PEPPOL): mandates elenca quelli di un paese. "
              "Dove outputDataFormats non è vuoto, come in Francia, si sceglie anche il formato del "
              "documento per chi riceve, con extra['output_data_format'] e, se serve, "
              "extra['output_data_format_version']. «Complete» vuol dire «processed and accepted» a "
              "destinazione; la risposta del destinatario sta in businessStatus, e da lì decide lo "
              "stato quando è «Approved», «Fully Paid» o un rifiuto. Le altre parole di un obbligo "
              "sono in supportedDocumentStatuses di mandates. Lo stato si legge almeno 10 secondi "
              "dopo l'invio; di un errore porta in raw anche l'analisi automatica (errorAnalysis). "
              "Un documento ricevuto si scarica in UBL, convertito da Avalara, quando "
              "è «Complete»; prima la risposta è 404. fetch_evidence scarica gli altri file, anche "
              "di un documento ricevuto: l'originale nel formato del paese, il PDF, le ricevute. "
              "La guida chiede di conservarli, con gli eventi che fetch_status lascia in raw. Il "
              "segno di chi ha già preso un documento non c'è, e non c'è una chiamata per "
              "accettare o rifiutare. Le notifiche portano la firma dentro il corpo, e il pacchetto "
              "non la verifica: valgono come avviso. Il motivo di un errore non c'è, e si legge con "
              "fetch_status.",
        notifications="both", setup_flags=("contract", "oauth2"),
        webhook_docs_url=f"{_AVALARA}/integration-guides/elr/ltb9326846416456/",
        document_states_url=f"{_AVALARA}/integration-guides/elr/enf3558404166902/",
        idempotency=IdempotencyKey(
            header="Idempotency-Key", repeated="same", source=f"{_AVALARA}/api/", verified_on=_READ),
        document_lookup=DocumentLookup(
            path="/documents?flow=out&$filter=documentNumber%20eq%20%27{number}%27", match="documentNumber",
            by="number", items="value", date_field="documentDate", source=f"{_AVALARA}/api/",
            verified_on=_READ),
        # Senza un ordine scelto l'elenco segue l'identificativo, e un documento nuovo può
        # finire in una pagina già letta.
        inbox=InboxCalls(
            path="/documents?flow=in&startDate={since_at}&endDate={until_at}&$orderBy=createdAt"
                 "&$top={limit}&$skip={offset}",
            file_path="/documents/{id}/$download", file_accept="application/vnd.oasis.ubl+xml",
            items="value", only={"flow": "in"}, more_field="@nextLink", page_size=200,
            time_format="%Y-%m-%dT%H:%M:%S", default_days=30, at_field="createdAt",
            sender_field="supplierName", number_field="documentNumber", date_field="documentDate",
            sdi_id_field="additionalDocAttributes.identificativoSdI",
            notification_match={"items.0.message.flow": "in"},
            notification_id_field="items.0.message.id",
            source=f"{_AVALARA}/integration-guides/elr/qjf3208498323890/", verified_on=_READ),
        evidence=EvidenceCalls(
            path="/documents/{id}/$download", kind="original",
            source=f"{_AVALARA}/integration-guides/elr/pse9014344707594/", verified_on=_READ),
        access_check=AccessCheck(path="/mandates", source=f"{_AVALARA}/api/", verified_on=_READ),
        sandbox=_tested(
            "public", url="https://api.sbx.avalara.com/einvoicing", auth_url="https://ai-sbx.avlr.sh",
            access="request", source=f"{_AVALARA}/integration-guides/elr/authenticating-in-avalara-elr/",
            signup_url=f"{_AVALARA}/integration-guides/elr/tlh8792062576116/",
            notes="Account, credenziali e dati separati dalla produzione. Serve il contratto Technology "
                  "Partner o l'accordo «Not-for-Resale (Sandbox)». Gli aggiornamenti arrivano qui prima "
                  "che in produzione.")),
    "vertex": _hub(
        "vertex", "Vertex e-Invoicing", "global", kind="compliance_suite",
        base_url="https://e-invoicing-message.vertexcloud.com/api/v1",
        auth_url="https://auth.vertexcloud.com", creds=("client_id", "client_secret"),
        docs="https://developer.vertexinc.com/einvoicing/docs/using-the-e-invoicing-api",
        docs_verified_on=_READ, supports=("send", "status"),
        extra={"auth_scheme": "oauth2", "token_path": "/oauth/token", "token_format": "json",
               "token_fields": {"audience": "verx://migration-api"},
               "upload_path": "/messages", "content_field": "message", "filename_field": "",
               "company_field": "", "id_field": "messageId",
               "status_path": "/messages/{id}?view=status", "status_field": "status",
               "message_field": "error.message",
               "status_map": {"PROCESSING": "pending", "TRANSIENT_ERROR": "pending",
                              "TRANSMITTED": "delivered", "ERROR": "error"}},
        notes="La «Messaging API», sulla piattaforma ecosio del gruppo Vertex, è quella per i nuovi "
              "clienti. La documentazione chiama l'indirizzo «example base URL»: farselo confermare, "
              "col formato del file, prima di andare in produzione. In Francia un messaggio "
              "TRANSMITTED con FLOW:SUBMITTED_NOT_TRANSMITTED non è stato consegnato. HANDLED e "
              "RETAINED hanno due spiegazioni diverse nelle due guide, e lo stato resta «unknown». Un "
              "messaggio si può rileggere al massimo 50 volte.",
        notifications="both", setup_flags=("contract", "oauth2"),
        webhook_docs_url="https://developer.vertexinc.com/einvoicing/docs/webhooks",
        document_states_url="https://connect.ecosio.com/reference/messaging-api-states-and-statuses-overview",
        sandbox=_tested(
            "public", url="https://e-invoicing-message-test.vertexcloud.com/api/v1",
            auth_url="https://auth.vertexcloud.com", access="request", source=_VERTEX_MESSAGING,
            notes="Credenziali separate da quelle di produzione, dal reparto commerciale. Per "
                  "l'accesso la documentazione dà un solo indirizzo: farsi confermare che vale "
                  "anche in prova.")),
    "fonoa": _hub(
        "fonoa", "Fonoa", "global", kind="compliance_suite", base_url="https://api.fonoa.com",
        docs=f"{_FONOA}/quickstart", docs_verified_on=_READ, supports=("send", "status"),
        extra={"auth_scheme": "apikey", "auth_header": "Ocp-Apim-Subscription-Key",
               "body_format": "xml", "content_type": "application/json", "id_field": "operation_id",
               "status_path": "/v1/transactions/{id}?decimal_amounts=true", "message_field": "errors.message",
               "status_map": {"PROCESSING": "pending", "SUCCESS": "delivered", "FAILURE": "error"}},
        missing_adapter="la fattura si manda campo per campo (POST /v1/transactions), e che cosa scrivere "
                        "cambia col paese: nome, tipo e codici dell'imposta, numerazione, campi ammessi. "
                        "Lo dicono le guide per paese, che Fonoa mostra solo ai clienti nella sua bacheca",
        access_check=AccessCheck(path="/onboarding/v2/companies?limit=1", verified_on=_READ,
                                 source=f"{_FONOA}/get_onboarding-v2-companies"),
        document_lookup=DocumentLookup(
            by="number", path="/v1/transactions?transaction_number={number}&decimal_amounts=true",
            items="transactions", match="transaction_number", id_field="operation_id",
            date_field="transaction_date", source=f"{_FONOA}/get_v1-transactions", verified_on=_READ),
        document_states_url=f"{_FONOA}/get-the-result",
        notes="Conformità fiscale per molti paesi, con una sola API. Il documento per l'autorità lo "
              "scrive Fonoa. Chi ha la guida del proprio paese può scrivere da sé il JSON della "
              "transazione e mandarlo con extra={'upload_path': '/v1/transactions'}: accesso, stato e "
              "ricerca funzionano. L'azienda che emette va registrata prima (POST "
              "/onboarding/v2/companies), e il suo identificativo sta in supplier.id. La stessa "
              "transaction_id non crea una seconda fattura: una non riuscita si rimanda con quella. "
              "L'esito può arrivare dopo più di 48 ore. La notifica dice che la transazione è stata "
              "lavorata e non com'è andata: si rilegge con fetch_status(resource_id). La sua firma è un "
              "token OIDC, che questo pacchetto non controlla.",
        notifications="both", webhook_docs_url=f"{_FONOA}/webhooks", setup_flags=("contract",),
        sandbox=_tested(
            "public", url="https://sandbox.fonoa.com", access="request", source=f"{_FONOA}/environments",
            notes="Con una chiave sua, chiesta a Fonoa. «Serves hardcoded data instead of real "
                  "integrations with the tax authorities». C'è anche una demo, "
                  "https://api-demo.fonoa.com, con un uso limitato.")),
    "sni": _hub(
        "sni", "SNI", "global", kind="compliance_suite",
        docs="https://snitechnology.net/wp-content/uploads/2026/07/"
             "SNI-TDS_-eDocument-Technical-Overview.doc.pdf",
        docs_verified_on=_READ, supports=("send", "status", "receive"),
        notes="SNI Teknoloji Hizmetleri A.Ş., turca, specializzata nei mandati fiscali (TR, IT, PL, "
              "RO…) dentro SAP. Nessun contratto d'API pubblico: la scheda tecnica di luglio 2026 dice "
              "REST o SOAP, con OAuth2 e JWT, o Basic da un indirizzo IP fisso, o una VPN. Chiedere a SNI "
              "accesso, percorsi e formati.",
        setup_flags=("contract",),
        sandbox=_tested("unknown", source="https://snitechnology.net/",
                        notes="Nessuna pagina pubblica parla di un ambiente di prova.")),
    "tungsten": _hub(
        "tungsten", "Tungsten e-Invoice Network (Tungsten Automation)", "global",
        kind="compliance_suite", docs=_TUNGSTEN, docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        notes="L'ex Tungsten Network, o OB10, di Tungsten Automation (prima Kofax). I fornitori "
              "mandano un file via SFTP, AS2 o HTTP, in un formato concordato durante "
              "l'attivazione: base_url e percorsi arrivano da lì. L'API REST documentata è di un altro "
              "prodotto, Tungsten e-Invoice Connect (https://docshield.tungstenautomation.com/"
              "eInvoiceConnect/en_US/help/eInvoiceConnect_help/eInvoiceConnect_help/c_tec-api.html): prende le "
              "fatture in ESXML2, l'XML di Tungsten, che questo pacchetto non scrive.",
        setup_flags=("contract",),
        sandbox=_tested(
            "private", access="request", source=_TUNGSTEN,
            notes="L'attivazione passa da un ambiente di prova, nel portale Supplier Connect: si "
                  "caricano file campione e si va in produzione quando sono approvati.")),
    "coupa": _hub(
        "coupa", "Coupa", "global", kind="compliance_suite", creds=("api_key", "company_id", "customer_id"),
        docs=_COUPA, docs_verified_on=_READ, supports=("send", "receive"), notifications="answer",
        endpoints_verified=True,
        notes="Le fatture dei fornitori entrano in cXML (InvoiceDetailRequest) sull'istanza del cliente, "
              "https://{cliente}.coupahost.com: è base_url. Il pacchetto le scrive dai campi di Invoice, e il file "
              "UBL non viaggia. api_key è il segreto condiviso, company_id l'identità del fornitore ed "
              "extra['customer_id'] quella del cliente: si concordano con lui, coi loro domini "
              "(extra['supplier_domain'] ed extra['customer_domain'], di norma DUNS). Ogni riga cita un ordine o un "
              "contratto con DocumentReference; se è un ordine serve anche il numero della sua riga, in "
              "LineItem.management_data («ORDER-LINE»). extra['contract'] vale per le righe che non citano niente. "
              "Sconti e maggiorazioni non hanno un campo: si manda il prezzo già scontato. Una nota di credito "
              "vuole numero e data della fattura, e il motivo in causale. L'esito è nella risposta, e una lettura "
              "dello stato per i fornitori non è pubblicata. Un numero di fattura già usato è respinto con lo "
              "stesso codice di un ordine sbagliato (417). Fra aziende italiane vale la fattura passata da SdI, e "
              "le pagine di Coupa non dicono chi la manda: va chiesto al cliente. Le fatture che un cliente di "
              "Coupa riceve non si scaricano da qui.",
        setup_flags=("contract",),
        sandbox=_tested(
            "private", access="request", source=_COUPA,
            notes="La prova si fa sull'istanza di test del cliente: «Talk to your customer about how "
                  "to test».")),
    "esker": _hub(
        "esker", "Esker", ("FR", "EU"), kind="compliance_suite", base_url="https://fr8.pdp-esker.fr",
        creds=("client_id", "client_secret"), docs=f"{_ESKER}/REST/PDP/Flow%20API/v1.3.0/Overview.html",
        docs_verified_on=_READ, endpoints_verified=True, supports=("send", "status", "receive"),
        extra={"auth_scheme": "oauth2", "token_path": "/api/v1/token", "upload_path": _ESKER_FLOWS,
               "status_path": f"{_ESKER_FLOWS}/{{id}}", "status_map": _ESKER_STATES},
        notes="Plateforme agréée francese, per chi manda e per chi riceve. L'API è il Flow Service della norma "
              "XP Z12-013, e prende UBL, CII e Factur-X. client_id e client_secret sono l'identificativo di una "
              "chiave API e la chiave: con nome e password di un utente c'è di norma il secondo fattore. Chi ha "
              "più organizzazioni, o chiama da più indirizzi IP, aggiunge Organization-Id e X-Persistence-Key in "
              f"extra['headers']. {_FRENCH_FILE}. Una fattura respinta brucia il suo numero: se non segue le "
              "regole francesi l'invio si ferma prima. "
              "Lo stato si ricava dai messaggi di ciclo di vita, che arrivano tutti insieme: chi manda molte "
              "fatture legge outcomes(). Una risposta vuole il codice del motivo (DOUBLON). Una fattura ricevuta "
              "non si segna come presa, e fra quelle ci sono le vendite che un cliente ha fatturato da sé.",
        notifications="polling", setup_flags=("contract", "oauth2"),
        document_states_url=f"{_ESKER}/Processes/AR/FrenchB2B/TransmissionStatusesCodes.html",
        rate_limits=(RateLimit(requests=2000, per="minute", scope="per utente", verified_on=_READ,
                               source=f"{_ESKER}/REST/PDP/Flow%20API/v1.3.0/POST_frb2b_v1_flows_search.html"),),
        responses=ResponseCalls(
            path=_ESKER_FLOWS, words=_FRENCH_ANSWERS, reason_for=_FRENCH_EXPLAINED,
            source=f"{_ESKER}/Processes/AR/FrenchB2B/TransmissionStatusesCodes.html", verified_on=_READ),
        sandbox=_tested(
            "credentials", access="request", source=f"{_ESKER}/Processes/AR/FrenchB2B/ConfiguringFrenchEInvoicing.html",
            notes="Gli altri prodotti di Esker parlano con la piattaforma allo stesso indirizzo in prova (QA) e in "
                  "produzione. Come si ottiene un conto di prova, e se le sue fatture partono, non è pubblicato: "
                  "chiederlo prima di mandarne una.")),
    "generix": _hub(
        "generix", "Generix Invoice Services", ("FR", "EU"), kind="compliance_suite",
        docs="https://www.generixgroup.com/fr/about-generix-e-invoicing", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        notes="Plateforme agréée francese, immatricolata col numero 0002 "
              f"({_GENERIX_PA}). Prende UBL, CII e Factur-X con l'API comune della norma AFNOR XP Z12-013 "
              "(https://www.generixgroup.com/fr/blog/cas-dusage-et-pdp-un-enjeu-cle-pour-linteroperabilite-de-la-"
              "facturation-electronique). L'indirizzo e l'accesso non sono pubblicati: chiedere base_url, accesso "
              f"e percorsi. {_FRENCH_FILE}.",
        setup_flags=("contract",),
        sandbox=_tested(
            "unknown",
            source="https://www.generixgroup.com/fr/blog/"
                   "standardisation-de-lapi-pdp-un-levier-essentiel-pour-la-conformite-fiscale",
            notes="L'articolo sull'API comune delle piattaforme parla di sandbox in generale. Della "
                  "propria non dice niente.")),
    "docaposte": _hub(
        "docaposte", "Docaposte (Maileva)", ("FR",), kind="compliance_suite",
        base_url="https://api.maileva.com", auth_url="https://connexion.maileva.com",
        creds=("client_id", "client_secret", "username", "password"),
        docs=f"{_MAILEVA}/envoi-et-suivi-de-factures-clients-2/", docs_verified_on=_READ, endpoints_verified=True,
        supports=("send", "status", "receive"),
        extra={"auth_scheme": "oauth2", "token_path": "/auth/realms/services/protocol/openid-connect/token",
               "token_auth": "fields",
               "token_fields": {"grant_type": "password", "client_id": "{client_id}",
                                "client_secret": "{client_secret}", "username": "{username}",
                                "password": "{password}"},
               "upload_path": "/invoices/v2/sendings", "status_path": "/invoices/v2/sendings/{id}",
               "status_map": _DOCAPOSTE_STATES},
        notes="Filiale digitale de La Poste, plateforme agréée attraverso la sua SERES "
              "(https://www.docaposte.com/presse/communique-de-presse/"
              "seres-immatriculation-plateforme-agreee-pa). L'API pubblica è quella di Maileva. "
              "L'accesso chiede insieme l'applicazione e l'utente, in un modo che Maileva deve abilitare "
              f"(«nécessite une qualification»). Prende UBL, CII e Factur-X, fino a 4 MB. {_FRENCH_FILE}: che "
              "cosa non va lo dice un avviso all'invio. Una UBL o una "
              "CII arriva solo a chi è nell'annuaire o su Chorus Pro: per la posta e per il portale "
              "serve un Factur-X, che questo pacchetto non scrive. Le loro opzioni (mail_options, "
              "portal_options) vanno in extra['extra_fields']. Un invio interrotto resta in bozza, non "
              "parte da solo e si cancella dal portale. Una fattura ricevuta si scarica in PDF, e la "
              "documentazione non dice se porta l'XML; il segno di chi l'ha già presa non c'è. Un rifiuto, "
              "una contestazione, una sospensione e un'approvazione in parte vogliono un motivo, col codice "
              "francese (DOUBLON). Le notifiche pubblicate riguardano la versione precedente dell'API: lo stato "
              "si chiede.",
        notifications="polling", setup_flags=("contract", "oauth2"),
        document_states_url=f"{_MAILEVA}/envoi-et-suivi-de-factures-clients-2/",
        access_check=AccessCheck(path="/invoices/v2/sendings?count=1", verified_on=_READ,
                                 source=f"{_MAILEVA}/envoi-et-suivi-de-factures-clients-2/"),
        inbox=InboxCalls(
            # start_index parte da 1. Il filtro sulla data c'è, senza dire se è un inizio.
            path="/incoming_invoices/v1/incoming_invoices?sort=creation_date&desc=creation_date"
                 "&start_index={offset}&count={limit}",
            file_path="/incoming_invoices/v1/incoming_invoices/{id}/download_archive",
            file_accept="application/pdf", items="incoming_invoices", at_field="creation_date",
            sender_field="sender.company_name", number_field="invoice.invoice_number",
            date_field="invoice.invoice_date", page_size=500,
            source=f"{_MAILEVA}/reception-et-suivi-de-factures-fournisseurs/", verified_on=_READ),
        evidence=EvidenceCalls(
            path="/invoices_lifecycle/v1/cdar_files/{id}/download_archive", zipped=True,
            via="recipients.delivery_statuses.cdar_file_id", file_accept="application/zip",
            source=f"{_MAILEVA}/cycle-de-vie-des-factures/", verified_on=_READ),
        responses=ResponseCalls(
            path="/invoices_lifecycle/v1/cdar_files/import_from_incoming_invoice",
            words={"acknowledged": "IN_PROCESS", "in_process": "IN_PROCESS", "under_query": "ON_HOLD",
                   "disputed": "UNDER_QUERY", "accepted": "ACCEPTED", "partly_accepted": "CONDITIONNALY_ACCEPTED",
                   "paid": "PAYMENT_SENT", "collected": "PAID", "refused": "REFUSED"},
            reason_for=_FRENCH_EXPLAINED, source=f"{_MAILEVA}/cycle-de-vie-des-factures/", verified_on=_READ),
        sandbox=_tested(
            "public", url="https://api.sandbox.maileva.net",
            auth_url="https://connexion.sandbox.maileva.net", access="request", source=f"{_MAILEVA}/",
            notes="Accessi separati, da chiedere dalla stessa pagina («Obtenez vos accès pour "
                  "l'environnement de test»).")),
    "iopole": _hub(
        "iopole", "Iopole", ("FR",), kind="access_point", base_url="https://api.iopole.com",
        creds=("client_id", "client_secret", "company_id"),
        docs=f"{_IOPOLE}/reference", docs_verified_on=_READ,
        supports=("send", "status", "receive", "notify"),
        extra={"auth_scheme": "oauth2", "token_path": "/realms/iopole/protocol/openid-connect/token",
               "headers": {"customer-id": "{company_id}"},
               "upload_path": "/v1/invoice", "body_format": "multipart", "content_field": "file",
               "filename_field": "", "company_field": "",
               "status_path": "/v1/invoice/{id}/status-history", "status_latest_by": "date",
               "status_field": "status.code", "status_map": _IOPOLE_STATES,
               "message_field": "json.responses.rejectionDetail.message",
               "notification_status_field": "status.code", "notification_id_field": "invoiceId"},
        notes="Plateforme agréée e access point Peppol, con l'API pubblica; company_id è l'UUID del "
              "cliente (customer-id). L'indirizzo dell'accesso in produzione non è pubblicato: "
              f"chiederlo a Iopole e passarlo in extra['auth_url']. {_FRENCH_FILE}: che cosa non va lo dice un "
              "avviso all'invio, perché Iopole controlla il file dopo averlo preso. Lo stato si legge su richiesta e "
              "non a intervalli: la cronologia ha un limite molto basso e chi insiste viene bloccato. "
              "Gli aggiornamenti arrivano per notifica, con un webhook per le fatture inviate "
              "(OUTBOUND) e uno per quelle ricevute (INBOUND): lo stato ha la stessa forma nei due. La "
              "loro firma copre metodo, indirizzo e impronta del corpo, e questo pacchetto non la "
              "verifica. confirm_received è per chi non ha un webhook. Un rifiuto, una contestazione e una "
              "sospensione vogliono un motivo: uno di quelli della pagina sendStatus, o il codice francese "
              "(DOUBLON). Iopole controlla una risposta dopo averla presa: se non parte lo dicono gli eventi "
              "OUTBOUND_STATUS_INVALID e OUTBOUND_STATUS_NOT_ALLOWED, e solo a un account operatore.",
        notifications="both", setup_flags=("contract", "oauth2"),
        webhook_docs_url=f"{_IOPOLE}/apiDescriptions/webhook/webhookObject",
        service_status_url="https://uptime.iopole.com",
        rate_limits=(RateLimit(requests=3600, per="minute", scope="per IP",
                               source=f"{_IOPOLE}/reference", verified_on=_READ),),
        access_check=AccessCheck(path="/v1.1/invoice/search?limit=1",
                                 source=f"{_IOPOLE}/apiDescriptions/invoice/searchInvoiceByFilter",
                                 verified_on=_READ),
        inbox=InboxCalls(
            path="/v1.1/invoice/search?q=invoice.direction:%22INBOUND%22%20AND%20"
                 "invoice.createDate:%3E%3D{since}&expand=businessData&offset={offset}&limit={limit}",
            file_path="/v1/invoice/{id}/download", items="data", only={"metadata.direction": "INBOUND"},
            id_field="metadata.invoiceId", at_field="metadata.createDate",
            sender_field="businessData.seller.name", number_field="businessData.invoiceId",
            page_size=200, default_days=30,
            confirm_path="/v1/invoice/{id}/markAsSeen", confirm_method="PUT",
            source=f"{_IOPOLE}/apiDescriptions/invoice/searchInvoiceByFilter", verified_on=_READ),
        evidence=EvidenceCalls(
            path="/v1/invoice/{id}/status-history", items="data", file_field="xml", at_field="date",
            source=f"{_IOPOLE}/apiDescriptions/status/searchStatusById", verified_on=_READ),
        responses=ResponseCalls(
            path="/v1/invoice/{id}/status",
            words={"acknowledged": "IN_HAND", "in_process": "IN_HAND", "under_query": "SUSPENDED",
                   "disputed": "DISPUTED", "accepted": "APPROVED", "partly_accepted": "PARTIALLY_APPROVED",
                   "refused": "REFUSED", "paid": "PAYMENT_SENT", "collected": "PAYMENT_RECEIVED"},
            body={"code": "{word}", "message": "{note}"}, reason_for=("under_query", "disputed", "refused"),
            source=f"{_IOPOLE}/apiDescriptions/status/sendStatus", verified_on=_READ),
        sandbox=_tested(
            "public", url="https://api.ppd.iopole.fr", auth_url="https://auth.preprod.iopole.fr",
            access="signup", source=f"{_IOPOLE}/reference", signup_url="https://labs.iopole.io",
            notes="Ambiente di preproduzione, che la guida chiama QA. La sandbox si apre da soli su "
                  "Iopole Labs.")),
    "voxel": _hub(
        "voxel", "Voxel (Amadeus)", ("ES", "FR"), kind="compliance_suite", docs_verified_on=_READ,
        docs="https://www.voxelgroup.net/", supports=("send", "status", "receive"),
        notes="Forte negli alberghi e nei viaggi, con la piattaforma Bavel; di Amadeus da marzo 2024. In "
              "Francia è plateforme agréée "
              "(https://www.voxelgroup.net/compliance/electronic-invoicing-france/). "
              "Nessun contratto d'API pubblico: chiedere accesso, percorsi e formati.",
        setup_flags=("contract",),
        sandbox=_tested("unknown", source="https://www.voxelgroup.net/about-voxel/",
                        notes="Nessuna pagina pubblica parla di un ambiente di prova.")),
    "seres": _hub(
        "seres", "SERES", ("ES", "FR"), kind="compliance_suite", docs_verified_on=_READ,
        docs="https://www.groupseres.com/en/e-invoice", supports=("send", "status", "receive"),
        notes="Del gruppo Docaposte; in Francia è plateforme agréée. L'API è citata e non "
              "documentata in pubblico: chiedere accesso, percorsi e formati.",
        setup_flags=("contract",),
        sandbox=_tested(
            "private", access="request", source=_DOCAPOSTE_REFORM,
            notes="Per la riforma francese c'è uno strumento di collaudo a disposizione dei clienti, "
                  "«selfcare/webchecker, outil de recette». L'indirizzo non è pubblicato; per la Spagna "
                  "nessuna pagina ne parla.")),
    "saphety": _hub(
        "saphety", "Saphety Invoice Network (Sovos)", ("PT",), kind="compliance_suite",
        base_url="https://dcn-solution.saphety.com/Dcn.Business.WebApi",
        creds=("username", "password", "company_id"),
        docs=f"{_SAPHETY}/notebooks/country-format-async-request.html", docs_verified_on=_READ,
        endpoints_verified=True, supports=("send", "status", "receive"),
        extra={"auth_scheme": "oauth2", "token_path": "/api/Account/getToken",
               "token_auth": "fields", "token_format": "json", "token_field": "Data",
               "token_fields": {"Username": "{username}", "Password": "{password}"},
               "upload_path": "/api/CountryFormatAsyncRequest/processDocument/"
                              "{company_id}/{document_type}/PT",
               "document_types": {"invoice": "INVOICE", "credit_note": "CREDIT_NOTE",
                                  "debit_note": "DEBIT_NOTE", "simplified_invoice": "SIMPLIFIED_INVOICE"},
               "body_format": "xml", "id_field": "Data", "error_field": "Errors",
               "status_path": "/api/CountryFormatAsyncRequest/{id}",
               "status_field": "Data.AsyncStatus", "message_field": "Data.ErrorList",
               # Prima gli stati della richiesta d'invio, poi quelli della fattura nell'archivio.
               "status_map": {"Queued": "pending", "Running": "pending", "Finished": "submitted",
                              "Error": "rejected", "Not_Sent": "pending", "Sending": "pending",
                              "Sent": "submitted", "Received": "delivered", "Paid": "accepted",
                              "Rejected": "rejected", "NotIntegrated": "not_delivered"}},
        notes="Oggi di Sovos. Vuole una UBL nel profilo portoghese: get_renderer('ubl', customization="
              "'urn:cen.eu:en16931:2017#compliant#urn:feap.gov.pt:CIUS-PT:2.0.0'). company_id è la "
              "partita IVA col prefisso (PT507957547). Lo stato arriva fino alla risposta del cliente. A "
              "chi non è collegato alla rete la fattura va per e-mail, se nella fattura c'è il suo "
              "indirizzo (BT-49), altrimenti resta non consegnata. Un documento ricevuto è consegnato "
              "(«Sent») appena lo si scarica, e poi Saphety vuole una risposta: accepted o refused. Uno "
              "bloccato (IsDocumentBlocked) si sblocca con una chiamata che questo trasporto non fa. Un "
              "invio rimasto senza risposta non si può cercare.",
        inbox=InboxCalls(
            # È una POST coi criteri nel corpo. Venti righe è l'esempio della pagina: il massimo non
            # è pubblicato, come non lo è il fuso degli orari.
            path="/api/InboundFinancialDocument/search", items="Data", id_field="Id",
            at_field="CreationDate", sender_field="SenderName", number_field="DocumentNumber",
            date_field="DocumentDate", first_page=0, page_size=20,
            file_path="/api/InboundFinancialDocument/pullDocument/{id}", marks_on_read=True,
            source=f"{_SAPHETY}/notebooks/receive-electronic-invoices.html", verified_on=_READ),
        evidence=EvidenceCalls(
            path="/api/OutboundFinancialDocument/documentFormats/{id}", kind="original",
            via="Data.OutboundFinancialDocumentId", items="Data", file_field="DocumentLink",
            source=f"{_SAPHETY}/notebooks/get-document-formats.html", verified_on=_READ),
        responses=ResponseCalls(
            path="/api/InboundFinancialDocument/status", method="PATCH",
            words={"accepted": "Accepted", "refused": "Rejected", "paid": "Paid"}, reason_for=("refused",),
            body={"Id": "{id}", "Status": "{word}", "Reason": "{reason}"},
            source=f"{_SAPHETY}/notebooks/set-inbound-document-status.html", verified_on=_READ),
        sandbox=_tested(
            "public", url="https://dcn-solution.saphety.com/Dcn.Sandbox.WebApi", access="signup",
            source=f"{_SAPHETY}/markdowns/api-configurations.html",
            notes="Registrazione libera al portale sandbox. Non consegna e non conserva: l'archivio "
                  "risponde sempre con la stessa fattura d'esempio, e le email vanno solo "
                  "all'indirizzo registrato. La ricezione si prova in un altro ambiente, «quality», con "
                  "un account di lì e sandbox_base_url='https://dcn-solution-qa.saphety.com/"
                  "Dcn.Business.WebApi'.")),
    "smartbill": _hub(
        "smartbill", "SmartBill", ("RO",), kind="accounting_platform",
        base_url="https://ws.smartbill.ro/SBORO/api", creds=("username", "password", "company_id"),
        extra={"auth_scheme": "basic"},
        docs=_SMARTBILL, docs_verified_on=_READ, supports=("send",),
        notes="Gestionale rumeno: riceve la fattura campo per campo, le dà il numero e la scrive lui. "
              "Parte solo una fattura che porta già il prossimo numero di una serie dell'account, e "
              "next_numbers dice quali sono. Una nota di credito è lo storno di una fattura intera. A "
              "e-Factura la manda SmartBill: da solo se un amministratore ha acceso l'invio automatico, "
              "altrimenti quando una persona lo chiede. L'API non dice se è partita e non dà né l'esito di "
              "ANAF né l'XML col suo sigillo: sono nel gestionale. Il PDF della fattura torna in "
              "result.transmitted. L'accesso è Basic: username è l'email dell'account, "
              "password il token, company_id il CIF com'è scritto in SmartBill.",
        notifications="none", endpoints_verified=True,
        document_states_url="https://ajutor.smartbill.ro/article/984-statusurile-si-validarea-e-facturii",
        access_check=AccessCheck(path="/series?cif={company_id}&type=f", source=_SMARTBILL, verified_on=_READ),
        rate_limits=(RateLimit(
            requests=30, per="second", every=10, source=_SMARTBILL, verified_on=_READ,
            scope="per token, poi un blocco di dieci minuti; un invio ne fa quattro, uno storno cinque"),),
        sandbox=_tested(
            "private", access="request", source=_SMARTBILL,
            notes="Un ambiente separato, con token che cominciano per sb_test_ e non valgono in "
                  "produzione. L'indirizzo e il modo di averlo non sono pubblicati: chiederli a "
                  "SmartBill.")),
}
