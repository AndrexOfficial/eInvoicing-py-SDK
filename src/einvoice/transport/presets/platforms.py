"""Gestionali, ERP e piattaforme di contabilità.

Ogni fatto si legge sulla pagina scritta accanto, aperta il 2026-12-26. Molti di
questi programmi non accettano un file già pronto: la fattura nasce lì, campo per
campo. In quel caso ``missing_adapter`` lo dice e il trasporto non parte.
"""
from __future__ import annotations

from dataclasses import replace
from functools import partial

from .compliance import _FRENCH_FILE
from .model import (
    AccessCheck,
    DocumentLookup,
    EvidenceCalls,
    IdempotencyKey,
    InboxCalls,
    ProviderPreset,
    RateLimit,
    ResponseCalls,
    WebhookSignature,
    _hub,
    _sandbox,
)
from .networks import PRESETS as _NETWORKS

#: Il giorno in cui sono state lette le pagine citate qui.
_READ = "2026-12-26"
_tested = partial(_sandbox, verified_on=_READ)

_DATEV = "https://developer.datev.de/de/product-detail/traffiqx-invoice/1.0.0"
_DATEV_HOST, _DATEV_CLIENT = "https://traffiqx-invoice.api.datev.de", "/traffiqx-clients/{company_id}"
_SAP_HELP = "https://help.sap.com/doc"
_SAGE = "https://developer.sage.com/e-invoicing/docs/v1.15.0"
_SAGE_API = "https://developer.sage.com/e-invoicing/apis/sage-e-invoicing/1.15.0/e-invoicing"
_PENNYLANE = "https://pennylane.readme.io"
_COMARCH = ("https://www.comarch.com/trade-and-services/data-management/e-invoicing/"
            "e-invoicing-in-poland-ksef/")
_SEEBURGER = "https://www.seeburger.com/resources/all-resources/data-sheets/seeburger-e-invoicing-hub"
_SEEBURGER_HELP = "https://help.cloud.seeburger.com/en/apps"
_CEGID_DOC = "https://developers.cegid.com/docreference/BusinessUnits/eFacture-APIM-CC-Doc"
_CEGID, _CEGID_LIMITS = f"{_CEGID_DOC}/external-app.html", f"{_CEGID_DOC}/rate-limiting.html"
_ABACUS = ("https://downloads.abacus.ch/fileadmin/ablage/abaconnect/htmlfiles/docs/restapi/"
           "abacus_authorization_rest_api.html")

#: Gli stati di una fattura elettronica in Pennylane
#: (https://pennylane.readme.io/reference/customer_invoicee_invoicing_status_updated).
#: ``approved`` è la piattaforma del destinatario che la accetta, ``accepted`` il destinatario.
_PENNYLANE_STATES = {
    "submitted": "pending", "sent": "pending", "approved": "delivered", "in_dispute": "delivered",
    "accepted": "accepted", "partially_collected": "accepted", "collected": "accepted",
    "rejected": "rejected", "refused": "rejected",
}

#: Gli stati di Sage (guides/invoice-lifecycle/invoice-statuses). «Rejected» lo dice una
#: piattaforma, «Refused» il destinatario.
_SAGE_STATES = {
    "Submitted": "pending", "New": "pending", "File Uploaded": "pending", "FileUploaded": "pending",
    "Issued by platform": "pending", "Received by platform": "pending",
    "Made Available": "delivered", "In Hand": "delivered", "Disputed": "delivered", "Suspended": "delivered",
    "Completed": "delivered",
    "Approved": "accepted", "Partially Approved": "accepted", "Payment Sent": "accepted",
    "Payment Received": "accepted",
    "Refused": "rejected", "Rejected": "rejected",
}
#: Una risposta si manda col codice dello stato, che comincia sempre così.
_SAGE_CODE = "00000000-0000-0000-0000-"
_BEXIO = "https://docs.bexio.com/"

PRESETS: dict[str, ProviderPreset] = {
    "datev": _hub(
        "datev", "DATEV", ("DE",), kind="accounting_platform", base_url=f"{_DATEV_HOST}/platform/v1",
        creds=("api_key", "company_id", "client_id"), docs=f"{_DATEV}/reference", docs_verified_on=_READ,
        supports=("send", "status", "receive"), notifications="polling", endpoints_verified=True,
        extra={"headers": {"X-Datev-Client-ID": "{client_id}", "X-App-Display-Name": "{app_name}"},
               "upload_path": f"{_DATEV_CLIENT}/outbox/structured-data",
               "status_path": f"{_DATEV_CLIENT}/outbox-documents/{{id}}/status",
               "id_field": "document_id", "status_field": "status",
               # «sent» è l'ultimo stato: chi riceve non risponde a DATEV.
               "status_map": {"inProcess": "pending", "userAction": "pending", "sent": "delivered",
                              "error": "rejected"}},
        access_check=AccessCheck(path=f"{_DATEV_CLIENT}/outbox-documents?status=inProcess",
                                 source=f"{_DATEV}/documentation/interface-requirements", verified_on=_READ),
        inbox=InboxCalls(
            path=f"{_DATEV_CLIENT}/inbox-documents?from_date={{since_at}}", id_field="document_id",
            confirmed_field="downloaded", file_path=f"{_DATEV_CLIENT}/inbox-documents/{{id}}",
            file_accept="application/zip", zipped=True, marks_on_read=True, source=f"{_DATEV}/reference",
            verified_on=_READ),
        evidence=EvidenceCalls(
            path=f"{_DATEV_CLIENT}/outbox-documents/{{id}}", kind="original", file_accept="application/zip",
            zipped=True, not_yet=(202,), source=f"{_DATEV}/reference", verified_on=_READ),
        notes="La DATEV E-Rechnungsplattform, con la TRAFFIQX® Invoice API. api_key è il token OAuth2 di un "
              "utente (authorization code con PKCE su signin.datev.de, scope «openid traffiqx:invoice»): vale "
              "trenta minuti e lo rinnova chi chiama, con un refresh token che si usa una volta sola. company_id "
              "è l'ID TRAFFIQX dell'azienda, che il cliente copia dalla piattaforma; client_id è quello dell'app "
              "nel portale, ed extra['app_name'] il suo nome, identico. Un PDF ZUGFeRD (profilo EN 16931) parte "
              "da solo; una UBL o una CII vuole accanto la copia leggibile in PDF/A-3, che scrive "
              "extra['view_pdf']. Il canale lo sceglie DATEV: prima da buyer_reference («TX:» e l'ID TRAFFIQX "
              "del cliente, o la Leitweg-ID), poi dall'indirizzo elettronico, che può essere un'email. I costi "
              "cambiano col canale. Dopo «sent» si scarica la fattura che DATEV ha scritto e spedito "
              "(fetch_evidence): è quella da conservare, coi file dell'archivio ZIP estratti uno per uno. Che "
              "cosa risponde il cliente non si sa. Una fattura "
              "ricevuta può non essere a norma, e chi la riceve va avvisato: raw['en_16931_compliant']. In "
              "produzione si entra dopo una verifica tecnica di DATEV, a pagamento (condizioni d'uso del "
              "portale, §B.I.6). Gli altri provider TRAFFIQX hanno la stessa API, con indirizzo e accesso loro.",
        setup_flags=("oauth2",),
        sandbox=_tested(
            "public", url=f"{_DATEV_HOST}/platform-sandbox/v1", access="signup",
            source=f"{_DATEV}/documentation/sandbox-details", signup_url="https://developer.datev.de/",
            notes="Basta un'app registrata nel portale; l'accesso è quello di produzione. Vale come ID TRAFFIQX "
                  "ogni numero da 13 a 15 cifre, e quelli da 1000000000000 a 1000000001000 danno gli errori "
                  "della tabella. Non spedisce e non riceve niente: ogni azienda ha le stesse sette fatture "
                  "d'esempio. I dati si cancellano di notte, dopo almeno 24 ore. Solo dati di prova.")),
    "sap_business_network": _hub(
        "sap_business_network", "SAP Business Network (Ariba)", "global", base_url="https://service-2.ariba.com",
        kind="accounting_platform", creds=("api_key", "company_id"), docs_verified_on=_READ,
        docs=f"{_SAP_HELP}/225179e7ec894118bc1d97cc28b66d15/2608/en-US/cxmlSolutions.pdf",
        supports=("send", "notify", "receive"), notifications="webhook", endpoints_verified=True,
        notes="Rete di fornitura. La fattura parte in cXML (InvoiceDetailRequest), scritta dai campi di Invoice: "
              "il file UBL non viaggia. company_id è l'ANID del fornitore, api_key il segreto condiviso scelto nel "
              "conto, extra['customer_id'] l'ANID del cliente, o un dizionario dalla partita IVA di ogni cliente al "
              "suo ANID. Ogni riga cita un ordine o un contratto del cliente con DocumentReference; se è un ordine "
              "serve anche il numero della sua riga, in LineItem.management_data («ORDER-LINE»). "
              "extra['contract'] vale per le righe che non citano niente, extra['without_order'] per un cliente che "
              "accetta fatture senza ordine. SAP risponde «accettata» e poi applica le regole del cliente: chi non "
              "le passa lo sa per email e dal conto. Gli stati che il cliente dà alla fattura arrivano a un "
              "indirizzo https di chi integra (answer_to, parse_notification) o si prendono dalla coda "
              "(pending_updates); una lettura dello stato non c'è. Una fattura respinta si rimanda col suo numero "
              "solo se il cliente lo ammette. L'indirizzo è quello del centro dati degli Stati Uniti, l'unico che "
              "la guida scrive: per un altro va in base_url. Gli allegati arrivano a 10 MB, salvo un altro limite "
              "del cliente. Fra aziende italiane vale la fattura passata da SdI: se il cliente l'ha attivato, la "
              "rete scrive la FatturaPA e la manda a SdI. Va chiesto prima, per non emetterla due volte. Le "
              "fatture ricevute sono in cXML, che il pacchetto non legge.",
        setup_flags=("contract",),
        sandbox=_tested(
            "credentials", access="request",
            source=f"{_SAP_HELP}/200d160380a24c9d92b163a88e320d12/2605/en-US/TestAccounts_1.pdf",
            notes="Account di prova gratuito, separato da quello vero. Nasce quando "
                  "l'amministratore sceglie «Switch To Test Account», o da solo quando si "
                  "accetta la richiesta di un cliente; prima un cliente deve avere abilitato "
                  "l'account di produzione. Il suo ANID finisce per «-T» (AN100000123-T), e così quello "
                  "del cliente: un ANID dell'altro ambiente è rifiutato prima di spedire.")),
    "seeburger": _hub(
        "seeburger", "SEEBURGER E-Invoicing Hub", ("DE", "EU"), kind="compliance_suite",
        docs=_SEEBURGER, docs_verified_on=_READ, supports=("send", "status", "receive"),
        notes="Piattaforma EDI tedesca. Le API del servizio si leggono e si scaricano dall'API Catalog, nel "
              f"portale clienti ({_SEEBURGER_HELP}/33/sections/D20230821T135800): lo apre chi amministra il conto "
              "dell'azienda, e da lì arrivano base_url, accesso e percorsi. SEEBURGER nomina due formati, JSON e il "
              "suo SEEXML: se prende una UBL già scritta va chiesto. Il servizio tiene i file dieci giorni.",
        setup_flags=("contract",),
        sandbox=_tested(
            "unknown", source=f"{_SEEBURGER_HELP}/8/sections/D20210624T142456",
            notes="Un indirizzo di prova dell'API non è pubblicato. L'app che spedisce le fatture (Invoice Delivery "
                  "Service) lavora «under real conditions in production mode» anche durante l'attivazione: lì una "
                  "fattura di prova si segna nel file, vuole un indirizzo e-mail per le prove e si cancella da sola "
                  "dopo trenta giorni.")),
    "comarch": _hub(
        "comarch", "Comarch e-Invoicing (Comarch EDI)", ("PL", "DE", "EU"),
        kind="compliance_suite", docs=_COMARCH, docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        missing_adapter="il collegamento documentato è un web service SOAP che prende Ecod-XML, l'XML di Comarch, "
                        "e la specifica del formato la dà il suo consulente EDI",
        notes="Copre KSeF in Polonia oltre a Peppol. La FA(3) la scrive Comarch dal formato concordato con chi "
              "manda, e una fattura che arriva la converte al contrario: un file nel formato nazionale non serve. "
              "Il web service è nella guida del suo ERP (https://hilfe.comarch.de/cee/index.php/documentation/"
              "einfuhrung-comarch-edi/): login e password di Comarch EDI, destinatari riconosciuti dal GLN, "
              "documenti in arrivo da chiedere. Per un altro collegamento chiedere a Comarch accesso, percorsi e "
              "formati. Chi vuole mandare la FA(3) a KSeF senza intermediari usa il fornitore «ksef».",
        setup_flags=("contract",),
        sandbox=_tested("unknown", source=_COMARCH,
                        notes="La pagina offre una dimostrazione e una prova del collegamento a "
                              "KSeF, su richiesta. Di un ambiente di prova dell'API non parla.")),
    # AutoInvoice e Maventa sono la stessa API: https://swagger.maventa.com/ si intitola
    # «AutoInvoice API documentation» ed elenca gli stessi due indirizzi.
    "visma": replace(
        _NETWORKS["maventa"], key="visma", name="Visma AutoInvoice",
        countries=("NO", "SE", "FI", "DK", "NL"), kind="accounting_platform",
        docs_url="https://swagger.maventa.com/", docs_verified_on=_READ,
        notes="AutoInvoice è il servizio di fatturazione dei gestionali Visma e gira sulla "
              "piattaforma Maventa: indirizzi, accesso e percorsi sono quelli del preset "
              "«maventa». client_id è l'UUID dell'azienda, "
              "client_secret la chiave dell'utente, vendor_api_key la chiave del software. In "
              "produzione si entra dopo un accordo (integrations@maventa.com). Una fattura "
              "«DELIVERED» è consegnata al canale e può ancora fallire. Una fattura ricevuta resta "
              "nell'elenco anche dopo lo scarico: gli identificativi già presi si tengono da parte, e "
              "since si prende un minuto prima dell'ultima lettura. L'elenco si chiede una o due volte "
              "al giorno, per il resto ci sono gli avvisi. Il primo scarico di ogni fattura si paga. Il "
              "file arriva nel formato in cui è stato scritto, se il pacchetto lo legge, altrimenti in "
              "Peppol BIS 3.0 e senza gli allegati, che dà fetch_attachments. Si risponde su Peppol a chi "
              "riceve risposte. A un'azienda danese che su Peppol non le riceve la risposta va su Nemhandel: "
              "l'assistenza di Maventa apre quella chiamata su richiesta. Dal 1° ottobre 2026 Maventa è "
              "parte di Inexchange, sempre nel gruppo Visma."),
    "exact": _hub(
        "exact", "Exact Online", ("NL", "BE"), kind="accounting_platform",
        base_url="https://start.exactonline.nl", creds=("api_key", "company_id"),
        docs="https://start.exactonline.nl/docs/HlpRestAPIResources.aspx", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        extra={"status_field": "Status", "status_map": {"10": "pending", "20": "pending", "50": "submitted"}},
        notes="Gestionale olandese diffuso fra le PMI. L'indirizzo è quello dei Paesi Bassi; per il Belgio "
              "base_url è https://start.exactonline.be. La fattura si crea campo per campo, si rilegge e si "
              "confronta; poi la stampa la registra e la manda con Peppol, che deve essere attivo "
              "nell'azienda: da lì non si cambia più. Quella da conservare è il documento che scrive Exact "
              "(result.transmitted). Il numero lo dà Exact, all'inserimento o alla stampa, e quale sarà il "
              "prossimo non è pubblicato: extra['accept_number'] = True tiene il suo. Registro, codici IVA, "
              "articoli e clienti sono quelli dell'azienda: dove ne va bene più d'uno si indicano in extra, e "
              "un'aliquota a zero vuole sempre il suo codice (extra['vat_codes']). L'accesso è OAuth2 col "
              "consenso di chi usa Exact: api_key è il token, che dura dieci minuti, e company_id il numero "
              "dell'azienda (division). Che cosa ne sia stato con Peppol lo dice InvoiceStatusInformation, "
              "coi testi che Exact non pubblica. L'assistenza di Exact scrive 60 chiamate al minuto per "
              "azienda: un invio ne fa una quindicina. Le fatture ricevute sono registrazioni d'acquisto coi "
              "documenti allegati: che fra questi ci sia l'XML originale non è scritto, e da qui non si leggono.",
        notifications="polling", endpoints_verified=True,
        webhook_docs_url="https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx"
                         "?name=WebhooksWebhookSubscriptions",
        access_check=AccessCheck(
            path="/api/v1/{company_id}/system/Divisions", verified_on=_READ,
            source="https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx?name=SystemSystemDivisions"),
        setup_flags=("oauth2",),
        sandbox=_tested(
            "credentials", access="request", source="https://www.exact.com/nl/app-store/developer",
            notes="Amministrazioni di prova con tutte le funzioni, sullo stesso indirizzo, comprese "
                  "nell'abbonamento per sviluppatori Exact Online Developer (a pagamento).")),
    "sage": _hub(
        "sage", "Sage E-Invoicing", ("FR",), kind="accounting_platform",
        base_url="https://api.e-invoicing.sage.com", auth_url="https://id.sage.com",
        creds=("client_id", "client_secret", "company_id"),
        docs=f"{_SAGE}/guides/send-e-invoices/send-an-e-invoice", docs_verified_on=_READ,
        supports=("send", "status", "receive", "notify"),
        extra={"auth_scheme": "oauth2", "token_path": "/oauth/token",
               "headers": {"Accept": "application/vnd.api+json"},
               "upload_path": "/datasets/{company_id}/e-invoices",
               "status_path": "/datasets/{company_id}/e-invoices/{id}",
               "status_field": "data.attributes.currentStatus.status", "status_map": _SAGE_STATES},
        notes="Oggi copre la Francia, dove Sage è plateforme agréée («Spain coming soon»). Le "
              "credenziali le dà il referente Sage; company_id è l'UUID del dataset dell'azienda, "
              "collegato a un punto di accesso con cui è registrato l'indirizzo di chi invia. Se i "
              "punti collegati sono più d'uno si sceglie con extra['access_point_id']. Prende una UBL "
              "o un Factur-X, 24 MB al massimo. La UBL si scrive con get_renderer('ubl', "
              "customization='urn:cen.eu:en16931:2017', process='B1', notes={'PMT': '…', 'PMD': '…', "
              "'AAB': '…'}) e con gli indirizzi francesi (0225) in endpoint_id; dove mancano si usa il "
              "SIREN. Che cosa le manca per le regole francesi lo dice un avviso all'invio. Il punto di "
              "accesso di prova controlla poco: "
              "un file che passa lì può essere respinto in produzione. Una notifica dice che lo stato è "
              "cambiato e non quale sia: si rilegge con fetch_status, che racconta anche un passaggio "
              "non riuscito. Sage Accounting è un altro prodotto, con un'altra API.",
        notifications="polling", endpoints_verified=True,
        webhook_docs_url=f"{_SAGE}/guides/notifications/overview",
        document_states_url=f"{_SAGE}/guides/invoice-lifecycle/invoice-statuses",
        idempotency=IdempotencyKey(header="Idempotency-Key", verified_on=_READ,
                                   source=f"{_SAGE}/guides/send-e-invoices/send-an-e-invoice"),
        access_check=AccessCheck(path="/datasets/{company_id}/accesspoints", source=_SAGE_API, verified_on=_READ),
        # L'adattatore cerca tre mesi per volta e lascia fuori le fatture inviate: l'elenco le ha tutte.
        inbox=InboxCalls(
            path="/datasets/{company_id}/e-invoices?filter=createdAt%20ge%20{since_at}%20and%20"
                 "createdAt%20le%20{until_at}",
            file_path="/datasets/{company_id}/e-invoices/{id}", items="data", next_field="links.next",
            more_field="meta.hasMore", at_field="meta.createdAt",
            sender_field="attributes.sender.accessPointAddressName", date_field="attributes.issuedDate",
            default_days=88,
            notification_match={"type": "com.sage.network.e-invoicing.api.einvoice.received"},
            notification_id_field="subject",
            source=f"{_SAGE}/guides/receive-e-invoices/query-e-invoices", verified_on=_READ),
        responses=ResponseCalls(
            path="/datasets/{company_id}/e-invoices/{id}/status",
            words={"acknowledged": f"{_SAGE_CODE}400000000000", "in_process": f"{_SAGE_CODE}400000000000",
                   "under_query": f"{_SAGE_CODE}800000000000", "disputed": f"{_SAGE_CODE}700000000000",
                   "partly_accepted": f"{_SAGE_CODE}600000000000", "accepted": f"{_SAGE_CODE}500000000000",
                   "paid": f"{_SAGE_CODE}900000000000", "collected": f"{_SAGE_CODE}110000000000",
                   "refused": f"{_SAGE_CODE}120000000000"},
            body={"data": {"type": "e-InvoiceStatus", "attributes": {"statusCode": "{word}"}}},
            reason_for=("under_query", "disputed", "partly_accepted", "refused"),  # BR-FR-CDV-15
            source=f"{_SAGE}/guides/invoice-lifecycle/send-a-status-update", verified_on=_READ),
        setup_flags=("contract", "oauth2"),
        sandbox=_tested(
            "public", url="https://api-sbx.e-invoicing.sage.com", auth_url="https://id.sage.com",
            access="request", source=f"{_SAGE}/get-started/environments",
            notes="Per le prove di integrazione di gestionali e partner. L'accesso è sullo stesso "
                  "host della produzione: cambiano le credenziali e l'audience "
                  "(snet-cloudops/sbx/network/api invece di snet-cloudops/network/api).")),
    "cegid": _hub(
        "cegid", "Cegid eConnect", ("FR", "ES"), kind="accounting_platform", docs=_CEGID,
        docs_verified_on=_READ, supports=("send", "status", "receive"),
        notes="La plateforme agréée di Cegid per la riforma francese. Servono una chiave di "
              "sottoscrizione (https://developers.cegid.com/) e la coppia client ID e segreto, "
              "che crea lo strumento eConnectCLI dato dal servizio professionale. Lo lancia chi possiede "
              "l'account Cegid dell'azienda, per un'applicazione che Cegid ha già registrato; il segreto dura "
              "un anno, se non si dice altro. Lo strumento dà anche il Customer ID: nelle chiamate va in "
              "x-cegid-efacture-customer-identifier, e la chiave di sottoscrizione in "
              "Ocp-Apim-Subscription-Key (extra['headers']). L'indirizzo di produzione, il percorso del token e "
              f"quello d'invio non sono pubblicati: chiederli a Cegid. {_FRENCH_FILE}.",
        setup_flags=("contract", "oauth2"),
        rate_limits=tuple(
            RateLimit(requests=requests, per="minute", scope=scope, source=_CEGID_LIMITS, verified_on=_READ)
            for requests, scope in ((500, "per cliente (Customer ID)"),
                                    (20, "per identità, solo le chiamate che non nominano il cliente"))),
        sandbox=_tested(
            "private", access="request", source=_CEGID,
            notes="Ambiente «sbox», con la chiave di sottoscrizione «Cegid eConnect Sandbox» e il "
                  "proprietario dell'account Cegid. La guida nomina https://api-sbox.econnect."
                  "cegid.com solo in un esempio di diagnosi: farselo confermare.")),
    "pennylane": _hub(
        "pennylane", "Pennylane", ("FR",), kind="accounting_platform",
        base_url="https://app.pennylane.com/api/external/v2",
        docs=f"{_PENNYLANE}/reference/createcustomerinvoiceeinvoiceimport", docs_verified_on=_READ,
        endpoints_verified=True, supports=("send", "status", "receive", "notify"),
        extra={"upload_path": "/customer_invoices/e_invoices/imports",
               "status_path": "/customer_invoices/{id}", "body_format": "multipart",
               "content_field": "file", "filename_field": "", "company_field": "",
               "extra_fields": {"send_to_pa": True}, "status_field": "e_invoicing.status",
               "message_field": "e_invoicing.reason", "status_map": _PENNYLANE_STATES,
               "notification_status_field": "data.object.e_invoicing.status",
               "notification_id_field": "data.object.id",
               "notification_match": {"event": "customer_invoice.e_invoicing_status_updated"}},
        notes="Contabilità francese e plateforme agréée. Il token è dell'azienda, con gli scope "
              "customer_invoices:all e supplier_invoices:all; uno dello studio vuole anche "
              "extra={'headers': {'X-Company-Id': '…'}}. Accetta UBL e CII («support is in alpha»), "
              f"oltre a Factur-X. {_FRENCH_FILE}: che cosa non va lo dice un avviso all'invio. "
              "L'invio non aspetta i controlli: un file sbagliato risulta respinto "
              "più tardi, nello stato. La notifica porta lo stato nuovo e non il motivo, che si legge "
              "con fetch_status. Dalle fatture d'acquisto si prendono quelle arrivate con la riforma, "
              "e non quelle caricate a mano; il segno di chi le ha già prese non c'è. Una fattura "
              "arrivata vale come approvata senza dire niente: «accepted» ritira una contestazione, e "
              "altrove è un errore 422. «disputed» e «refused» vogliono come reason una delle parole "
              f"di {_PENNYLANE}/reference/putsupplierinvoiceeinvoicestatus, e il rifiuto archivia la "
              "fattura.",
        notifications="both", webhook_docs_url=f"{_PENNYLANE}/docs/list-of-events",
        document_states_url=f"{_PENNYLANE}/reference/customer_invoicee_invoicing_status_updated",
        webhook_signature=WebhookSignature(
            header="X-Pennylane-Signature", algorithm="hmac-sha256", encoding="hex",
            signature_field="v1", timestamp_field="t", signed_content="{timestamp}.{body}",
            source=f"{_PENNYLANE}/docs/authorization", verified_on=_READ),
        rate_limits=(RateLimit(requests=25, per="second", every=5, scope="per token",
                               source=f"{_PENNYLANE}/docs/rate-limiting-1", verified_on=_READ),),
        document_lookup=DocumentLookup(
            # filter=[{"field":"invoice_number","operator":"eq","value":"{number}"}]
            path="/customer_invoices?filter=%5B%7B%22field%22%3A%22invoice_number%22%2C%22operator%22%3A"
                 "%22eq%22%2C%22value%22%3A%22{number}%22%7D%5D",
            match="invoice_number", by="number", items="items", date_field="date",
            source=f"{_PENNYLANE}/reference/getcustomerinvoices", verified_on=_READ),
        inbox=InboxCalls(
            path="/supplier_invoices?limit={limit}&cursor={cursor}", file_path="/supplier_invoices/{id}",
            items="items", next_field="next_cursor", more_field="has_more", at_field="created_at",
            number_field="invoice_number", date_field="date",
            notification_match={"event": "supplier_invoice.e_invoicing_received"},
            notification_id_field="data.object.id",
            source=f"{_PENNYLANE}/reference/getsupplierinvoices", verified_on=_READ),
        responses=ResponseCalls(
            path="/supplier_invoices/{id}/e_invoice_status", method="PUT",
            words={"disputed": "disputed", "accepted": "approved", "refused": "refused"},
            body={"status": "{word}", "reason": "{reason}"}, reason_for=("disputed", "refused"),
            source=f"{_PENNYLANE}/reference/putsupplierinvoiceeinvoicestatus", verified_on=_READ),
        access_check=AccessCheck(path="/me", source=f"{_PENNYLANE}/reference/getme", verified_on=_READ),
        sandbox=_tested(
            "credentials", access="signup",
            source="https://help.pennylane.com/fr/articles/18773-creer-un-environnement-de-test",
            notes="Gratuito, sullo stesso indirizzo: si crea da «Mon compte», «Environnements de "
                  "test», e il token si genera lì dentro. Prova le chiamate e non il giro fra le "
                  "piattaforme: «le statut de la facture reste à Envoyé».")),
    "bexio": _hub(
        "bexio", "bexio", ("CH",), kind="accounting_platform",
        base_url="https://api.bexio.com", auth_url="https://auth.bexio.com",
        docs=_BEXIO, docs_verified_on=_READ, supports=("send", "status"),
        extra={"status_path": "/2.0/kb_invoice/{id}", "status_field": "kb_item_status_id", "status_map": {
            "7": "pending", "8": "submitted", "31": "submitted", "16": "accepted", "9": "accepted"}},
        notes="Gestionale svizzero per PMI: la fattura si crea campo per campo, si confronta da bozza e "
              "poi si emette. La fattura da conservare è il PDF che scrive bexio (result.transmitted), con la "
              "parte QR se il conto la prevede. Al cliente arriva con l'email di bexio (extra['email']) o "
              "mandandogli il PDF; per eBill l'API non ha una chiamata, e nemmeno "
              "per le note di credito. Con la numerazione automatica accesa la fattura deve portare il "
              "prossimo numero, che dice next_number. I totali si arrotondano come dice la valuta "
              "nell'account (nell'esempio della pagina i franchi a 0.05): la differenza va in "
              "Invoice.rounding. L'accesso è OAuth2 col consenso di chi usa bexio: api_key è il token, coi "
              "permessi kb_invoice_edit, contact_edit e, per scegliere il conto da un IBAN, "
              "bank_account_show. I token personali sono «strictly intended for personal use». Le fatture dei "
              "fornitori (/4.0/purchase/bills) sono registrazioni contabili coi file allegati, inserite da una "
              "persona o da un programma: da qui non si leggono.",
        notifications="polling", endpoints_verified=True,
        access_check=AccessCheck(path="/3.0/users/me", source=_BEXIO, verified_on=_READ),
        setup_flags=("oauth2",),
        sandbox=_tested(
            "credentials", access="signup", source="https://www.bexio.com/en-CH/api/sandbox-account",
            signup_url="https://www.bexio.com/en-CH/api/sandbox-account",
            notes="Account di prova per sviluppatori sullo stesso indirizzo: 30 giorni, "
                  "rinnovabili fino a sei mesi.")),
    "abacus": _hub(
        "abacus", "Abacus", ("CH",), kind="accounting_platform", docs=_ABACUS,
        docs_verified_on=_READ, supports=("send", "receive"),
        notes="ERP svizzero. L'API risponde sul server Abacus del cliente: base_url è il suo. api_key è un token "
              "OAuth2 che dura dieci minuti: chi chiama lo chiede a quel server (/oauth/oauth2/v1/token, client "
              "credentials) con un utente di servizio, creato in Abacus nel programma Q981, o Q910 per i dati "
              "delle applicazioni. La guida pubblica si ferma qui: le chiamate per le fatture si leggono sul "
              "server, in /swagger-ui/index.html, e da lì arrivano upload_path e i nomi dei campi.",
        setup_flags=("oauth2",),
        sandbox=_tested("unknown", source=_ABACUS,
                        notes="La guida non parla di un ambiente di prova. Chiedere ad Abacus o al "
                              "rivenditore un'installazione di prova.")),
}
