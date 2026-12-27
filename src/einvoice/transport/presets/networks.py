"""Access point Peppol e reti di interscambio.

Ogni fatto viene dalla documentazione ufficiale del fornitore, letta il giorno
in :data:`_READ`; la pagina è accanto al fatto. ``endpoints_verified`` è vero
solo dove indirizzo, accesso, invio e stato stanno in un contratto pubblico e il
preset li segue: le richieste sono ricostruite in
``tests/test_presets_networks.py``.
"""
from __future__ import annotations

from typing import Any

from .model import (
    AccessCheck,
    DocumentLookup,
    EvidenceCalls,
    IdempotencyKey,
    InboxCalls,
    ProviderPreset,
    RateLimit,
    ResponseCalls,
    SandboxCredential,
    WebhookSignature,
    _hub,
    _sandbox,
)

#: Il giorno in cui è stata letta la documentazione di ogni fornitore qui sotto.
_READ = "2026-12-26"

_EVERYTHING = ("send", "status", "receive")
#: Avvisa, e ``parse_notification`` legge i suoi avvisi.
_NOTIFIES = (*_EVERYTHING, "notify")
#: Una chiamata per rileggere lo stato non c'è.
_NO_STATUS_CALL = ("send", "receive")

# ── le pagine citate più volte ─────────────────────────────────────────────
#: La documentazione di Storecove vuole un accesso: questa è l'ultima copia
#: pubblica della pagina ufficiale.
_STORECOVE_DOCS = "https://web.archive.org/web/20260716232240/https://www.storecove.com/docs/"
_PAGERO_FILE_API = "https://app.swaggerhub.com/apis-docs/pagero-api/file-api/2.7.0"
#: Il 26/12/2026 i siti per sviluppatori di Basware non si aprivano: queste sono le ultime copie pubbliche.
_BASWARE_GUIDE = "https://web.archive.org/web/20260611075114/https://developer.basware.com/en/api/network/guide"
_BASWARE_API = "https://web.archive.org/web/20250117085442/https://network-developer.basware.com/api/"
_TRADESHIFT_API = "https://developers.tradeshift.com/rest/docs/api"
_BANQUP_DOCS = "https://docs.btx.banqup.com/docs/"
_BANQUP_ACCESS = f"{_BANQUP_DOCS}api-guides/api-fundamentals/api-authentication"
_ECOSIO_REFERENCE = "https://connect.ecosio.com/reference/messaging-api"
_B2B_DOCS = "https://docs.b2brouter.net/en/developers/"
_B2B_OPENAPI = "https://app.b2brouter.net/api/v20260626/bundled/openapi.yaml"
_TICKSTAR_SPEC = "https://app.swaggerhub.com/apis/galaxygateway/Transaction-API/2.1.30"
_QVALIA_API = "https://api.qvalia.io/api-documentation/apis/transaction-api"
_QVALIA_WEBHOOKS = "https://api.qvalia.io/api-documentation/apis/partner-api/webhooks"
_BILLIT_DOCS = "https://docs.billit.be/docs/"
_INEXCHANGE_DOCS = "https://api.inexchange.com/docs/"
_GEP_DOCS = "https://docs.messagesnetwork.com/"
_MAVENTA_DOCS = "https://documentation.maventa.com/"
_MAVENTA_SPEC = ("https://gitlab.com/maventa/reference-implementation-java/-/raw/main/"
                 "ax_swagger_doc_formatted.json")
_APIX_DOCS = "https://wiki.apix.fi/rest-api-for-external-usage"

# ── Tickstar e Galaxy Gateway: una piattaforma, due nomi ───────────────────
_TICKSTAR: dict[str, Any] = {
    "base_url": "https://api.galaxygw.com/transaction-api/1.0",
    "auth_url": "https://auth.tickstar.com",
    "creds": ("client_id", "client_secret"),
    "docs": _TICKSTAR_SPEC, "docs_verified_on": _READ, "supports": _NOTIFIES,
    "extra": {
        "auth_scheme": "oauth2", "token_path": "/oauth2/token",
        "body_format": "xml", "upload_path": "/transactions?networkType=PEPPOL",
        "id_field": "transactionId", "status_path": "/transactions/{id}",
        "status_field": "transmissionStatus",
        "notification_match": {"direction": "OUTBOUND"}, "notification_id_field": "transactionId",
        "notification_status_field": "transmissionStatus",
        # «REJECTED» è di ``correlations``: il no di chi ha ricevuto, dopo la consegna.
        "status_map": {"PENDING": "pending", "DELIVERED": "delivered", "FAILED": "not_delivered",
                       "REJECTED": "rejected"}},
    "endpoints_verified": True, "notifications": "both",
    "document_states_url": _TICKSTAR_SPEC, "webhook_docs_url": _TICKSTAR_SPEC,
    "access_check": AccessCheck(path="/secure-ping", source=_TICKSTAR_SPEC, verified_on=_READ),
    # Di un documento il file si scarica in due chiamate: l'elenco dei suoi file, poi lui.
    "inbox": InboxCalls(
        path="/transactions?direction=INBOUND&networkType=PEPPOL&state=COMPLETED,ACKNOWLEDGED"
             "&createdAfter={since_at}&sort=created,transactionId&limit={limit}",
        items="items", id_field="transactionId", at_field="created", sender_field="metadata.corner1Identifier",
        next_field="pagination.links.next", page_size=50,
        file_path="/transactions/{id}/artefacts?type=INBOUND_SOURCE",
        confirm_path="/transactions/{id}/acknowledge", confirm_method="PUT",
        notification_match={"direction": "INBOUND"}, notification_id_field="transactionId",
        source=_TICKSTAR_SPEC, verified_on=_READ),
    "idempotency": IdempotencyKey(header="Idempotency-Key", repeated="same", source=_TICKSTAR_SPEC,
                                  verified_on=_READ),
    "sandbox": _sandbox(
        "public", url="https://api.test.galaxygw.com/transaction-api/1.0",
        auth_url="https://auth.test.galaxygw.com", access="request",
        signup_url="https://www.tickstar.com/freesignup/",
        source=_TICKSTAR_SPEC, verified_on=_READ,
        notes="Collegata alla rete Peppol di prova (SMK). Si chiede un account di prova dal sito. Lo stesso "
              "servizio risponde anche su https://api.test.se.tickstar.com/transaction-api/1.0."),
    "setup_flags": ("contract", "oauth2"),
}

PRESETS: dict[str, ProviderPreset] = {
    "storecove": _hub(
        "storecove", "Storecove", "EU", base_url="https://api.storecove.com/api/v2",
        creds=("api_key", "company_id"),
        docs="https://app.storecove.com/docs", docs_verified_on=_READ, supports=(*_NO_STATUS_CALL, "notify"),
        endpoints_verified=True,
        extra={
            "auth_scheme": "bearer", "upload_path": "/document_submissions",
            "content_field": "document.rawDocumentData.document", "filename_field": "", "company_field": "",
            "extra_fields": {"document": {"documentType": "invoice",
                                          "rawDocumentData": {"parseStrategy": "ubl"}}},
            "id_field": "guid",
            # §3.3.4: gli esiti arrivano solo così. Dopo «succeeded» parla il destinatario.
            "notification_match": {"event_type": "document_submission", "event_group": "invoice"},
            "notification_id_field": "guid", "notification_status_field": "event",
            "notification_message_field": "details",
            "status_map": {
                "cleared": "pending", "succeeded": "delivered", "acknowledged": "delivered",
                "in_process": "delivered", "under_query": "delivered",
                "accepted": "accepted", "conditionally_accepted": "accepted", "partially_paid": "accepted",
                "paid": "accepted", "rejected": "rejected",
                "failed": "not_delivered", "no_action_taken": "not_delivered"}},
        notifications="webhook", webhook_docs_url=_STORECOVE_DOCS,
        idempotency=IdempotencyKey(body_field="idempotencyGuid", repeated="refused", source=_STORECOVE_DOCS,
                                   verified_on=_READ),
        # §5.1.8: la coda degli avvisi, ricevuti ed esiti insieme. Ne dà uno per volta, che
        # l'adattatore apre: il documento sta nel testo di ``body``.
        inbox=InboxCalls(
            path="/webhook_instances/", id_field="guid", page_size=1, queue=True,
            file_path="/received_documents/{id}/original", file_field="original",
            confirm_path="/webhook_instances/{id}", confirm_method="DELETE",
            notification_match={"event_type": "received_document", "event_group": "invoice", "event": "received"},
            notification_id_field="document_guid", source=_STORECOVE_DOCS, verified_on=_READ),
        evidence=EvidenceCalls(
            path="/document_submissions/{id}/evidence", kind="delivery", file_field="evidence.xml",
            not_yet=(404,), source=_STORECOVE_DOCS, verified_on=_READ),
        # ``{reason_list}`` e ``{reason_note}`` li riempie l'adattatore: da quale elenco di Peppol
        # viene il motivo, e il motivo a parole. L'incasso è un altro documento, e lo scrive lui.
        responses=ResponseCalls(
            path="/document_submissions", reason_for=("under_query", "partly_accepted", "refused"),
            words={"acknowledged": "AB", "in_process": "IP", "under_query": "UQ", "partly_accepted": "CA",
                   "accepted": "AP", "refused": "RE", "paid": "PD", "collected": "payment_received_notification"},
            body={"forDocumentGuid": "{id}", "document": {
                "documentType": "invoice_response", "invoiceResponse": {
                    "responseCode": "{word}", "note": "{note}", "effectiveDate": "{date}",
                    "clarifications": [{"clarificationCode": "{reason}", "clarificationCodeType": "{reason_list}",
                                        "clarification": "{reason_note}"}]}}},
            source=_STORECOVE_DOCS, verified_on=_READ),
        service_status_url="https://storecove.statuspage.io/",
        notes="Access point Peppol e DBNAlliance; raggiunge anche SdI, FACe e KSeF. La documentazione vuole un "
              "accesso. company_id è il legalEntityId di chi emette, un numero. Il destinatario Storecove lo legge "
              "nel documento; per indicarne altri si passano legalEntityId e routing in extra['extra_fields'], "
              "insieme a document: quel campo sostituisce quello del preset. Lo stato arriva solo con gli avvisi. "
              "Storecove li manda a un indirizzo dell'applicazione, e non sono firmati: si proteggono con Basic o "
              "con un'intestazione propria. Oppure li tiene in una coda, uno per volta, esiti e fatture ricevute "
              "insieme: si leggono con next_notice e si tolgono con confirm_received. Lo stesso documento mandato "
              "due volte riceve un 422: il primo invio era arrivato. Una fattura francese si dichiara incassata "
              "solo per intero, nel giorno in cui lo si fa.",
        sandbox=_sandbox(
            "credentials", source="https://www.storecove.com/us/en/mystorecove/faq", verified_on=_READ,
            access="request", signup_url="https://www.storecove.com/start-now/",
            notes="Stesso indirizzo: la prova è un account a parte, con le sue chiavi, collegato alle reti di "
                  "prova (Peppol, DBNAlliance, FACe, KSeF, Finvoice; SdI è simulato). Le email partono davvero. "
                  "L'approvazione di un mittente può chiedere un giorno. Per gli enti pubblici francesi non c'è "
                  "una prova. La chiave non ha un segno che la distingua.")),
    "pagero": _hub(
        "pagero", "Pagero (Thomson Reuters)", "global", base_url="https://api.pageroonline.com",
        auth_url="https://sso.pageroonline.com", docs="https://pagero.github.io/", docs_verified_on=_READ,
        creds=("client_id", "client_secret", "username", "password"), supports=_EVERYTHING,
        endpoints_verified=True, notifications="polling",
        extra={
            "auth_scheme": "oauth2", "token_path": "/oauth/v2/oauth-token", "token_auth": "fields",
            "token_fields": {"grant_type": "password", "client_id": "{client_id}",
                             "client_secret": "{client_secret}", "username": "{username}",
                             "password": "{password}"},
            "body_format": "multipart", "upload_path": "/file/v2/files",
            "content_field": "payload", "filename_field": "senderReference", "company_field": "sendingCompanyId",
            "extra_fields": {"sendMode": "Production", "documentType": "Invoice"},
            "id_field": "id", "status_path": "/file/v2/files/{id}/fileparts", "status_field": "items.0.status",
            "status_map": {"Processing": "pending", "AwaitingInteraction": "pending", "Error": "error",
                           "Cancelled": "not_delivered", "NoStatus": "delivered"}},
        access_check=AccessCheck(path="/company/v1/companies", verified_on=_READ,
                                 source="https://app.swaggerhub.com/apis-docs/pagero-api/company-api/1.0.1"),
        notes="Rete globale, a contratto; il prodotto oggi si chiama ONESOURCE Pagero. client_id e client_secret li "
              "dà Pagero (partner@pagero.com); un utente con più aziende passa anche company_id. L'indirizzo è "
              "quello della regione europe1: un'azienda in un'altra, come europe2 per la Francia, aggiunge "
              "extra['region']. La File API segnala solo i file fermi o in errore; quando non ne restano l'esito "
              "sta nella Document API (https://pagero.github.io/document-api-doc/). Una fattura consegnata può "
              "tornare in errore giorni dopo: fetch_problems le trova tutte, e va chiamato a intervalli regolari. "
              "Le fatture ricevute si prendono entro 90 giorni, nel formato di chi riceve o, con "
              "extra['received_format']='source', in quello di chi le ha emesse; gli allegati a parte li dà "
              "fetch_attachments. Si risponde a tutte tranne che in Turchia.",
        setup_flags=("contract", "oauth2"),
        sandbox=_sandbox(
            "credentials", source="https://pagero.github.io/additional-functionality/send-modes/",
            verified_on=_READ, access="request",
            credential=SandboxCredential(parameter="sendMode", value="Certification", place="body",
                                         request="/file/v2/files", source=_PAGERO_FILE_API, verified_on=_READ),
            notes="Un ambiente di prova separato per il pubblico non c'è: la prova è un modo di invio. "
                  "«Certification» lavora il documento e non lo consegna. «Test» invece arriva al destinatario, "
                  "contrassegnato come prova: va concordato prima.")),
    "basware": _hub(
        "basware", "Basware", "global", base_url="https://api.basware.com",
        docs=_BASWARE_API, docs_verified_on=_READ, creds=("username", "password"), supports=_EVERYTHING,
        extra={"auth_scheme": "basic"}, notifications="polling",
        access_check=AccessCheck(path="/v2/notifications?page=1&pageSize=1", source=_BASWARE_API, verified_on=_READ),
        idempotency=IdempotencyKey(body_field="clientToken", source=_BASWARE_API, verified_on=_READ),
        inbox=InboxCalls(
            path="/v2/notifications?page={page}&pageSize={limit}", file_path="/v3/invoices/{id}",
            items="notifications", only={"actionCode": "Received"}, id_field="acknowledgementId",
            at_field="notificationCreated", sender_field="data.accountingSupplierParty.partyName",
            number_field="data.externalDocumentIdentifier.id", date_field="data.issueDate",
            more_field="hasMoreItems", page_size=5000, queue=True, file_accept="application/json",
            confirm_path="/v2/notifications/{id}", confirm_method="DELETE", source=_BASWARE_API, verified_on=_READ),
        responses=ResponseCalls(
            path="/v2/notifications", words={"accepted": "DocumentAccepted", "refused": "DocumentRejected"},
            source=_BASWARE_API, verified_on=_READ),
        notes="Rete per grandi aziende, a contratto. La fattura viaggia nel JSON di Basware, scritto campo per campo: "
              "ciò che quel JSON non sa dire (ritenute, scissione dei pagamenti) si rifiuta prima di spedire. Il "
              "cliente si raggiunge all'indirizzo che ha dato lui (Party.endpoint_id ed endpoint_scheme: «0088», "
              "«GLN», «DUNS»…), o alla partita IVA europea. Esiti e fatture ricevute stanno in una coda sola: si "
              "legge con pending_notices, e una voce confermata non si rilegge. Approvare e rifiutare va concordato "
              "con chi emette. Il servizio delle notifiche lo abilita Basware. Fra aziende italiane vale la fattura "
              "passata da SdI, e la documentazione non dice se la manda la rete. Il contratto è quello delle ultime "
              "copie pubbliche: conviene farlo confermare a Basware, anche per il tipo delle note di credito, che la "
              "pagina scrive «CreditNode».",
        setup_flags=("contract",), endpoints_verified=True,
        sandbox=_sandbox(
            "public", url="https://test-api.basware.com", source=_BASWARE_GUIDE, verified_on=_READ, access="request",
            notes="Il conto di prova si chiede all'assistenza di Basware. Indirizzo letto sulla copia archiviata "
                  "della guida ufficiale: chiedere conferma.")),
    "tradeshift": _hub(
        "tradeshift", "Tradeshift", "global", base_url="https://api.tradeshift.com/tradeshift/rest/external",
        docs="https://developers.tradeshift.com/docs/guides/get-started", docs_verified_on=_READ,
        supports=_EVERYTHING,
        extra={
            "auth_scheme": "bearer", "headers": {"Accept": "text/xml"},
            "body_format": "xml", "content_type": "text/xml", "answer_format": "xml",
            "upload_path": "/documents/dispatcher?documentId={idempotency_key}&documentProfileId={document_type}",
            "id_field": "DocumentId", "status_path": "/documents/{id}/metadata", "status_field": "UnifiedState",
            # Restano fuori le parole che non dicono com'è andata: REPLACED, CORRECTED, CANCELED…
            "status_map": {
                "IN_TRANSIT": "pending", "PENDING_NOT_A_CONTACT": "pending", "IN_CLEARANCE": "pending",
                "SENT": "submitted", "DELIVERED": "delivered", "OVERDUE": "delivered",
                "DISPUTED_BY_RECEIVER": "delivered", "ACCEPTED": "accepted", "PAID_UNCONFIRMED": "accepted",
                "PAID_CONFIRMED": "accepted", "FAILED_DELIVERY": "not_delivered",
                "REJECTED_BY_RECEIVER": "rejected"}},
        endpoints_verified=True, notifications="polling", document_states_url=_TRADESHIFT_API,
        access_check=AccessCheck(path="/account/info", source=_TRADESHIFT_API, verified_on=_READ),
        inbox=InboxCalls(
            path="/documents?stag=inbox&type=invoice&type=creditnote&withouttag=einvoice&createdAfter={since_at}"
                 "&ascending=true&populatePersonInfo=false&page={page}&limit={limit}",
            items="Document", id_field="DocumentId", number_field="ID", at_field="SentReceivedTimestamp",
            first_page=0, queue=True, file_path="/documents/{id}", file_accept="text/xml",
            confirm_path="/documents/{id}/tags/einvoice", confirm_method="PUT",
            source=_TRADESHIFT_API, verified_on=_READ),
        evidence=EvidenceCalls(path="/documents/{id}/dispatches/latest", kind="delivery", file_accept="text/xml",
                               not_yet=(404,), source=_TRADESHIFT_API, verified_on=_READ),
        responses=ResponseCalls(path="/documents/{id}/statechange", method="PUT",
                                words={"accepted": "BusinessAccept"}, source=_TRADESHIFT_API, verified_on=_READ),
        notes="Rete propria e access point Peppol. api_key è un token OAuth 2.0 che l'utente concede "
              "all'applicazione; dura 10-30 minuti e si rinnova con il suo refresh token. Per inviare serve il "
              "profilo del documento, che dipende da chi riceve: extra['document_types']={'invoice': "
              "'ubl.invoice.2.1.de', 'credit_note': 'ubl.creditnote.2.1.de'}. validate_document dice se il documento "
              "lo rispetta, senza mandarlo. L'esito si chiede: la forma dei loro webhook non è pubblicata. Una "
              "fattura ricevuta e confermata prende l'etichetta «einvoice», che si vede nell'interfaccia. Da qui si "
              "accetta soltanto: i codici per rifiutare, contestare o dire pagata non sono pubblicati.",
        setup_flags=("oauth2",),
        sandbox=_sandbox(
            "public", url="https://api-sandbox.tradeshift.com/tradeshift/rest/external",
            source="https://developers.tradeshift.com/docs/guides/get-started", verified_on=_READ,
            access="signup", signup_url="https://sandbox.tradeshift.com/register/",
            notes="Account di prova gratuito e separato. L'applicazione, col suo Client Id, si crea "
                  "nell'app Developer dell'ambiente di prova.")),
    "unifiedpost": _hub(
        "unifiedpost", "Banqup (ex Unifiedpost)", ("BE", "NL", "FR", "EU"),
        base_url="https://api.btx.eu.banqup.com", creds=("client_id", "client_secret", "company_id"),
        docs=f"{_BANQUP_DOCS}recipes/e-invoicing/generate-ubl", docs_verified_on=_READ,
        supports=_EVERYTHING, endpoints_verified=True, notifications="polling",
        extra={
            "auth_scheme": "oauth2", "token_path": "/oauth2/client_credential/gettoken",
            "connector": "com.unifiedpost.btx.connectors:peppol",
            "status_path": "/documents/core/transaction/v2/spaces/{company_id}/documents/{id}",
            # Le parole di ``status.delivery`` e quelle di ``status.document``. «CANCELED» resta
            # fuori: annulla chi ha emesso, e non è un esito.
            "status_map": {
                "SENDING": "pending", "READY_TO_SEND": "pending", "SENT": "delivered", "RECEIVED": "delivered",
                "DELIVERY_FAILED": "not_delivered", "DELIVERY_REJECTED": "rejected",
                "AWAITING_VALIDATION": "pending", "VALIDATING": "pending", "VALIDATED": "pending",
                "INVALID": "rejected",
                "FULLY_APPROVED": "accepted", "DISPUTED": "delivered", "REFUSED": "rejected"}},
        document_states_url=f"{_BANQUP_DOCS}api-guides/e-invoicing/sales-invoice-flow",
        access_check=AccessCheck(
            path="/documents/core/transaction/v2/spaces/{company_id}/documents?pageSize=1",
            source=f"{_BANQUP_DOCS}einvoicing/einvoicing_core/list-documents-v-2", verified_on=_READ),
        idempotency=IdempotencyKey(
            body_field="externalKey", repeated="refused",
            source=f"{_BANQUP_DOCS}einvoicing/einvoicing_core/create-document-v-2", verified_on=_READ),
        inbox=InboxCalls(
            path="/documents/core/transaction/v2/spaces/{company_id}/documents?folder=PURCHASES"
                 "&category=INVOICE,CREDIT_NOTE&include=timestamps&sortBy=createdAt.asc"
                 "&createdAt[gte]={since_at}&page={page}&pageSize={limit}",
            items="documents", id_field="id", at_field="timestamps.createdAt",
            sender_field="metadata.supplier.legalName", number_field="metadata.documentNumber",
            date_field="metadata.issueDate", first_page=0, page_size=200,
            # I file del documento: l'adattatore ne sceglie uno e lo scarica dal suo indirizzo.
            file_path="/documents/core/transaction/v1/spaces/{company_id}/documents/{id}/representations",
            source=f"{_BANQUP_DOCS}recipes/e-invoicing/process-purchase-invoices", verified_on=_READ),
        responses=ResponseCalls(
            path="/documents/core/v1/spaces/{company_id}/documents/{id}:{word}",
            words={"accepted": "approve", "disputed": "dispute", "refused": "refuse"},
            reason_for=("disputed", "refused"), body={"reason": "{reason}", "otherReason": "{note}"},
            source=f"{_BANQUP_DOCS}einvoicing/einvoicing_core/dispute-document", verified_on=_READ),
        rate_limits=(
            RateLimit(requests=100_000, per="hour", scope="produzione", source=_BANQUP_ACCESS, verified_on=_READ),
            RateLimit(requests=500_000, per="hour", every=12, scope="produzione", source=_BANQUP_ACCESS,
                      verified_on=_READ),
            RateLimit(requests=10_000, per="hour", scope="prova", source=_BANQUP_ACCESS, verified_on=_READ),
            RateLimit(requests=50_000, per="hour", every=12, scope="prova", source=_BANQUP_ACCESS,
                      verified_on=_READ)),
        notes="Il gruppo Unifiedpost si chiama oggi Banqup Group. Forte in Belgio e Paesi Bassi; la Francia ha "
              "un indirizzo suo (https://api.btx.fr.banqup.com). Il token dura cinque minuti. company_id è "
              "l'identificativo dello spazio dell'azienda (spaceId), e l'applicazione va ammessa dal suo "
              "amministratore. Parte un file Peppol BIS Billing 3.0, senza valori negativi. L'invio aggiunge il "
              "cliente all'anagrafica se non c'è, crea il documento, carica il file, lo fa convalidare e ne chiede "
              "la consegna. Una fattura che la convalida respinge viene tolta, così il numero resta libero. "
              "Ripetere un invio interrotto riprende lo stesso documento. La consegna va su Peppol: con "
              "extra['connector'] vuoto sceglie Banqup, e a chi non è su Peppol manda un'e-mail. Le fatture "
              "ricevute non hanno un segno di lettura: si chiedono da una data in poi. Per contestare o rifiutare "
              "serve un motivo del loro elenco. Le prove di consegna non sono pubblicate.",
        setup_flags=("contract", "oauth2"),
        sandbox=_sandbox(
            "public", url="https://api.cve.btx.eu.banqup.com", access="request",
            signup_url="https://dev.cve.btx.banqup.com/",
            source="https://docs.btx.banqup.com/docs/api-guides/getting-started/faq", verified_on=_READ,
            notes="È l'ambiente che Banqup chiama CVE, uno per tutte le regioni. Le credenziali si creano sul suo "
                  "portale per sviluppatori; ogni API chiesta va approvata. La documentazione nomina anche un "
                  "ambiente UAT (https://api.uat.btx.eu.banqup.com, per la Francia "
                  "https://api.uat.btx.fr.banqup.com).")),
    "ecosio": _hub(
        "ecosio", "ecosio (Vertex)", ("AT", "DE", "EU"), base_url="https://api.ecosio-hub.com/api/v1",
        creds=("username", "password", "app_key"),
        docs=_ECOSIO_REFERENCE, docs_verified_on=_READ, supports=_EVERYTHING,
        extra={
            "auth_scheme": "basic", "headers": {"X-APP-KEY": "{app_key}"},
            "upload_path": "/delivery", "content_field": "message", "filename_field": "", "company_field": "",
            "id_field": "messageId", "error_field": "failure",
            "status_path": "/delivery/{id}", "status_field": "state", "message_field": "failure.details",
            "status_map": {
                "PROCESSING": "pending", "REQUEST_RECEIVED": "pending", "RECEIVED": "pending",
                "EXCEPTION_UNDER_REVIEW": "pending",
                "DELIVERED": "delivered", "PROCESSED": "delivered", "SENT": "delivered",
                "FORWARDED": "delivered", "PICKEDUP": "delivered",
                "EXCEPTION_CUSTOMER": "rejected", "EXCEPTION": "error", "ONBOARDING": "error"}},
        endpoints_verified=True, notifications="polling",
        document_states_url="https://connect.ecosio.com/reference/messaging-api-states-and-statuses-overview",
        service_status_url="https://ecosio-status.com/",
        access_check=AccessCheck(path="/securityCredentials", source=_ECOSIO_REFERENCE, verified_on=_READ),
        # Le pagine cominciano a multipli di trenta. L'elenco va dal messaggio più recente.
        inbox=InboxCalls(
            path="/fetch?limit=30&offset={offset}", items="messages", id_field="messageId",
            filename_field="fileName", at_field="receivedAt", sender_field="senderName", page_size=30,
            file_path="/msg/{id}", file_field="message",
            confirm_path="/callback/{id}", confirm_body={"result": True},
            source="https://connect.ecosio.com/reference/getmessagelist", verified_on=_READ),
        # 202 senza corpo o 409: il messaggio è ancora in viaggio.
        evidence=EvidenceCalls(
            path="/documents/{id}", kind="original", file_accept="application/zip", zipped=True, not_yet=(202, 409),
            source="https://connect.ecosio.com/reference/get_api-v1-documents-messageid", verified_on=_READ),
        notes="EDI e access point Peppol, del gruppo Vertex dal 2024. UBL e identificativi si concordano "
              "all'attivazione: prima, un formato ignoto è respinto. Lo stesso documento entro sei ore riceve "
              "361 DOUBLE_SUBMISSION: il primo era arrivato. Quali stati si vedono dipende dallo «state mode» "
              "scelto da ecosio per il collegamento. Cinque errori in cinque minuti bloccano il collegamento (429) "
              "fino alla fine della finestra. Fra i messaggi ricevuti ci sono anche ordini e altro: il tipo è in "
              "raw['documentTypeId'], il formato è quello concordato. La conferma dice a chi ha mandato che il "
              "messaggio è stato elaborato. L'ora di arrivo è quella a ecosio: per non perdere niente conviene "
              "confermare, più che contare su since. Le prove di un invio sono un archivio ZIP con l'originale, il "
              "documento finale e la ricevuta.",
        setup_flags=("contract",),
        sandbox=_sandbox(
            "public", url="https://api.test.ecosio-hub.com/api/v1", access="request",
            source="https://connect.ecosio.com/reference/getting-started-with-our-api", verified_on=_READ,
            notes="Le API sono per partner e clienti enterprise. Il collegamento di prova, con utente, password e "
                  "app key, lo prepara ecosio (support@ecosio.com).")),
    "b2brouter": _hub(
        "b2brouter", "B2Brouter", ("ES", "IT", "EU"), base_url="https://api.b2brouter.net",
        creds=("api_key", "company_id"),
        docs=f"{_B2B_DOCS}start-using-our-api/introduction/", docs_verified_on=_READ, supports=_NOTIFIES,
        extra={
            "auth_scheme": "apikey", "auth_header": "X-B2B-API-Key",
            "headers": {"X-B2B-API-Version": "2026-06-26"},
            "upload_path": "/accounts/{company_id}/invoices/import?send_after_import=true",
            "body_format": "xml", "content_type": "application/octet-stream",
            "id_field": "invoice.id", "sdi_id_field": "invoice.to_net_id", "error_field": "invoice.errors",
            "status_path": "/invoices/{id}", "status_field": "invoice.state",
            "message_field": "invoice.errors.error",
            "notification_match": {"code": "issued_invoice.state_change"},
            "notification_id_field": "data.invoice_id", "notification_status_field": "data.state",
            "notification_message_field": "data.reasons.text",
            "status_map": {
                "sending": "pending", "new": "pending",
                # «sent»: consegnata al canale, la conferma non è ancora arrivata.
                "sent": "pending", "issued": "submitted",
                # «registered» in Italia è la ricevuta di consegna di SdI.
                "registered": "delivered", "received": "delivered", "read": "delivered",
                "downloaded": "delivered",
                "accepted": "accepted", "allegedly_paid": "accepted", "payment_processed": "accepted",
                "paid": "accepted",
                # «error» è anche lo scarto di SdI e il destinatario che non c'è:
                # il documento non è arrivato e va corretto.
                "refused": "rejected", "rejected": "rejected", "invalid": "rejected", "error": "rejected"}},
        endpoints_verified=True, notifications="both",
        webhook_docs_url=f"{_B2B_DOCS}essential-guides/webhooks/",
        webhook_signature=WebhookSignature(
            header="X-B2Brouter-Signature", algorithm="hmac-sha256", signature_field="s", timestamp_field="t",
            signed_content="{timestamp}.{body}", source=f"{_B2B_DOCS}essential-guides/webhooks/",
            verified_on=_READ),
        document_states_url="https://docs.b2brouter.net/en/user-guide/sending-documents/status-issued-invoices/",
        rate_limits=(
            RateLimit(requests=1000, per="minute", scope="produzione",
                      source=f"{_B2B_DOCS}testing/environments/", verified_on=_READ),
            RateLimit(requests=600, per="minute", scope="prova",
                      source=f"{_B2B_DOCS}testing/environments/", verified_on=_READ)),
        access_check=AccessCheck(path="/accounts", source=_B2B_OPENAPI, verified_on=_READ),
        document_lookup=DocumentLookup(
            path="/accounts/{company_id}/invoices?type=IssuedInvoice&number={number}"
                 "&date_from={date}&date_to={date}&limit=500",
            match="number", by="number", items="invoices", id_field="id", date_field="date",
            source=_B2B_OPENAPI, verified_on=_READ),
        # Una fattura confermata (ack) esce dall'elenco.
        inbox=InboxCalls(
            path="/accounts/{company_id}/invoices?type=ReceivedInvoice&limit={limit}&offset={offset}",
            items="invoices", at_field="created_at", sender_field="contact.tin_value", number_field="number",
            date_field="date", sdi_id_field="from_net_id", page_size=500, queue=True,
            file_path="/invoices/{id}/as/original", confirm_path="/invoices/{id}/ack",
            notification_match={"code": "received_invoice.created"}, notification_id_field="data.invoice_id",
            source=f"{_B2B_DOCS}common-use-cases/receive-integrate-and-manage-received-invoices/",
            verified_on=_READ),
        evidence=EvidenceCalls(
            path="/invoices/{id}/as/legal", kind="original", not_yet=(422,),
            source=f"{_B2B_DOCS}essential-guides/download-invoice/", verified_on=_READ),
        # Contestare e approvare in parte vogliono un campo in più: li scrive l'adattatore.
        responses=ResponseCalls(
            path="/invoices/{id}/mark_as", body={"state": "{word}", "reason": "{note}", "reason_code": "{reason}"},
            words={"acknowledged": "read", "accepted": "accepted", "refused": "refused", "paid": "paid",
                   "collected": "paid"},
            source="https://developer.b2brouter.net/reference/mark-as-invoice", verified_on=_READ),
        notes="Legge UBL, CII, Facturae e FatturaPA e consegna su Peppol, SdI, FACe e altri canali: il canale è "
              "quello del cliente in B2Brouter, o quello predefinito dell'account. company_id è l'identificativo "
              "dell'account. Le notifiche possono arrivare in disordine: prima di agire si rilegge lo stato con "
              "fetch_status, come consiglia B2Brouter. Una fattura ricevuta si può anche contestare (disputed) o "
              "approvare in parte (partly_accepted), col motivo in note. In produzione serve un abbonamento "
              "eDocExchange.",
        sandbox=_sandbox(
            "credentials", source=f"{_B2B_DOCS}testing/sandbox/", verified_on=_READ, access="signup",
            signup_url="https://app.b2brouter.net/en/register",
            credential=SandboxCredential(prefix="test_", live_prefix="prod_",
                                         source=f"{_B2B_DOCS}testing/environments/", verified_on=_READ),
            notes="Stesso indirizzo: decide la chiave. La trasmissione è simulata (niente Peppol, niente email) e "
                  "gli stati avanzano da soli; le notifiche partono. Al massimo cinque account. Destinatari di "
                  "prova, schema 0088: 9508397101047 registrato, 9506215594996 rifiuta, 9500047420799 non "
                  "raggiungibile.")),
    "tickstar": _hub(
        "tickstar", "Tickstar (Xero)", ("SE", "EU"),
        notes="Infrastruttura Peppol usata da altri fornitori; dal 2021 è di Xero. L'UBL parte nella busta SBDH, "
              "che scrive il pacchetto. La chiave di idempotenza vale 14 giorni: dopo una consegna fallita lo "
              "stesso file riceve la stessa risposta, e serve un file corretto. extra['mls_type']='ALWAYS_SEND' "
              "chiede a chi riceve tutte le conferme. Fra i documenti arrivati si elencano le fatture. Le notifiche "
              "non sono firmate: si proteggono con Basic, con un token o col certificato.",
        **_TICKSTAR),
    "galaxygw": _hub(
        "galaxygw", "Galaxy Gateway (Tickstar)", ("SE", "EU"),
        notes="È la stessa piattaforma del preset «tickstar», col nome della sua API: gli indirizzi sono quelli. "
              "Per un'integrazione nuova conviene «tickstar».",
        **_TICKSTAR),
    "qvalia": _hub(
        "qvalia", "Qvalia", ("SE", "EU"), base_url="https://api.qvalia.com", creds=("api_key", "company_id"),
        docs=_QVALIA_API, docs_verified_on=_READ, supports=_NOTIFIES,
        extra={
            "auth_scheme": "apikey", "auth_header": "Authorization", "body_format": "xml",
            "upload_path": "/transaction/{company_id}/{document_type}/outgoing",
            "document_types": {"invoice": "invoices", "credit_note": "creditnotes"},
            "status_path": "/transaction/{company_id}/invoices/outgoing/status"
                           "?integrationId={id}&includeRead=true",
            "id_field": "data.integrationId", "status_field": "data.0.metadata.status.status",
            "message_field": "data.0.metadata.status.error",
            "notification_match": {"direction": "outgoing"},
            "notification_id_field": "integrationId", "notification_status_field": "status.status",
            "notification_message_field": "error",
            "status_map": {"pending": "pending", "delayed": "pending", "warning": "pending",
                           "processed": "delivered", "processed_with_warning": "delivered",
                           "error": "not_delivered"}},
        endpoints_verified=True, notifications="both", webhook_docs_url=_QVALIA_WEBHOOKS,
        webhook_signature=WebhookSignature(
            header="X-Qvalia-Signature", algorithm="hmac-sha256", signature_field="v1", timestamp_field="t",
            signed_content="{timestamp}.{body}", source=_QVALIA_WEBHOOKS, verified_on=_READ),
        document_states_url=_QVALIA_WEBHOOKS,
        idempotency=IdempotencyKey(header="Idempotency-Key", repeated="same", source=_QVALIA_API, verified_on=_READ),
        access_check=AccessCheck(path="/transaction/{company_id}/invoices/outgoing/status?limit=1",
                                 source=_QVALIA_API, verified_on=_READ),
        # I percorsi sono quelli delle fatture: l'adattatore li ripete per le note di credito e per il
        # self-billing, e segna i documenti letti.
        inbox=InboxCalls(
            path="/transaction/{company_id}/invoices/incoming/status?includeRead=true&limit={limit}&offset={offset}"
                 "&from={since}",
            items="data", id_field="integrationId",
            file_path="/transaction/{company_id}/invoices/incoming?integrationId={id}&includeRead=true",
            file_accept="application/xml",
            notification_match={"eventType": "new_document", "direction": "incoming"},
            notification_id_field="integrationId", source=f"{_QVALIA_API}/invoice-apis", verified_on=_READ),
        # Il corpo è una Invoice Response di Peppol, che scrive l'adattatore.
        responses=ResponseCalls(
            path="/transaction/{company_id}/invoiceresponses/outgoing",
            words={"acknowledged": "AB", "in_process": "IP", "under_query": "UQ", "partly_accepted": "CA",
                   "accepted": "AP", "refused": "RE", "paid": "PD"},
            reason_for=("under_query", "partly_accepted", "refused"),
            source=f"{_QVALIA_API}/invoice-apis", verified_on=_READ),
        notes="Access point nordico: prende UBL Peppol, XRechnung e CII. company_id è il numero dell'azienda "
              "nell'indirizzo delle chiamate. Un documento arrivato in CII si scarica in UBL. Fra quelli ricevuti ci "
              "sono anche le fatture self-billing, che chi compra emette a nome dell'azienda: sono vendite. Il segno "
              "di lettura è uno per account: due programmi sullo stesso account si dividono i documenti. Le "
              "notifiche ci sono dal piano Large. La stessa chiave di idempotenza vale 24 ore e restituisce la "
              "prima risposta. Un altro documento con lo stesso numero e lo stesso destinatario riceve un 409, che "
              "porta l'identificativo del primo; per sostituirlo c'è extra['upload_path'] con ?overwrite=true.",
        setup_flags=("contract",),
        sandbox=_sandbox(
            "public", url="https://api-test.qvalia.com", source=_QVALIA_API, verified_on=_READ, access="request",
            signup_url="https://app.qvalia.com/#/signup?paymentPlan=SC_MEDIUM",
            notes="Le API ci sono dal piano Medium. La chiave di prova è diversa da quella di produzione.")),
    "opuscapita": _hub(
        "opuscapita", "OpusCapita (GEP)", ("FI", "SE", "NO", "EU"),
        creds=("client_id", "client_secret", "company_id"),
        docs=f"{_GEP_DOCS}documentation/messaging/upload-api", docs_verified_on=_READ, supports=_NO_STATUS_CALL,
        extra={
            "auth_scheme": "oauth2", "token_path": "/api/v1/gettoken",
            "token_fields": {"scope": "api://businessnetwork/.default"},
            "offering_segment": "invoicesending", "process": "Billing",
            "document_types": {"invoice": "Invoice", "credit_note": "CreditNote"},
            "upload_path": "/api/v1/{offering_segment}/bizdoc?process={process}&documentType={document_type}"
                           "&technicalSenderId={company_id}",
            "body_format": "multipart", "content_field": "file", "filename_field": "", "company_field": ""},
        # L'esito si chiede alla Track API, e dove si entra lì non è scritto.
        notifications="polling",
        rate_limits=(
            RateLimit(requests=60, per="minute", scope="file inviati; indicativo",
                      source=f"{_GEP_DOCS}documentation/messaging/upload-api", verified_on=_READ),),
        notes="Rete nordica per grandi aziende, dal luglio 2024 del gruppo GEP: oggi è GEP Business Network. Un file "
              "XML, JSON o ZIP entra con la Upload API. client_id, client_secret e scope arrivano col contratto, e "
              "con loro si concordano i valori che portano il documento al servizio giusto: company_id è il "
              "technicalSenderId; gli altri stanno in extra['offering_segment'], extra['process'], "
              "extra['document_types'] ed extra['implementation_key'], e qui valgono quelli della specifica per "
              "una fattura. Lo scope, se è un altro, va in extra['token_fields']. La risposta conferma l'arrivo, "
              "non la consegna: l'esito è nel portale o nella Track API, che ha credenziali sue e un accesso non "
              "pubblicato. Le fatture in arrivo GEP le consegna a un'API del cliente. Gli indirizzi di produzione "
              "non sono pubblicati: chiederli a GEP e passarli in base_url ed extra['auth_url'].",
        setup_flags=("contract", "oauth2"),
        sandbox=_sandbox(
            "public", url="https://restapi-staging.messagesnetwork.com",
            auth_url="https://auth-staging.messagesnetwork.com", access="request", verified_on=_READ,
            source=f"{_GEP_DOCS}upload-api",
            notes="Lo «Staging Environment», l'unico indirizzo della specifica. Le credenziali di prova sono separate "
                  "da quelle vere e le dà il responsabile del progetto in GEP. Che cosa succede lì ai documenti "
                  "caricati non è scritto.")),
    "billit": _hub(
        "billit", "Billit", ("BE", "NL"), base_url="https://api.billit.be/v1", creds=("api_key", "company_id"),
        docs=f"{_BILLIT_DOCS}send-ubl-to-peppol-1", docs_verified_on=_READ, supports=_NO_STATUS_CALL,
        endpoints_verified=True,
        extra={
            "auth_scheme": "apikey", "auth_header": "ApiKey",
            "headers": {"PartyID": "{company_id}", "Idempotency-Version": "2"},
            "upload_path": "/peppol/sendxml", "content_field": "XML", "content_encoding": "text",
            "filename_field": "", "company_field": "", "id_field": "InboxItemID"},
        notifications="answer", webhook_docs_url=f"{_BILLIT_DOCS}webhooks",
        webhook_signature=WebhookSignature(
            header="Billit-Signature", algorithm="hmac-sha256", signature_field="s", timestamp_field="t",
            signed_content="{timestamp}.{body}", source=f"{_BILLIT_DOCS}verify-signature", verified_on=_READ),
        idempotency=IdempotencyKey(header="Idempotency-Key", source=f"{_BILLIT_DOCS}idempotency-v2",
                                   verified_on=_READ),
        access_check=AccessCheck(path="/account/accountInformation", verified_on=_READ,
                                 source="https://docs.billit.be/reference/account_getaccountinformation-1"),
        # L'adattatore unisce i due identificativi di una voce: uno è per il file, l'altro per il resto.
        # Il fuso dell'ora non è pubblicato: si legge come UTC.
        inbox=InboxCalls(
            path="/peppol/inbox", items="InboxItems", id_field="InboxItemID", at_field="CreationDate",
            sender_field="SenderPeppolID", page_size=10, queue=True,
            file_path="/files/{id}", file_field="FileContent", filename_field="FileName",
            confirm_path="/peppol/inbox/{id}/confirm",
            source=f"{_BILLIT_DOCS}get-supplier-invoices-and-responses-from-sales-invoices", verified_on=_READ),
        responses=ResponseCalls(
            path="/peppol/inbox/{id}/refuse", words={"refused": "refuse"}, body={"RefusalReason": "{reason}"},
            source="https://docs.billit.be/reference/v1peppolinboxinboxitemidrefuse", verified_on=_READ),
        notes="Access point belga. Manda l'UBL sulla sola rete Peppol: l'esito è nella risposta (200, inserita nella "
              "rete; 400, non inviata) e uno stato da rileggere non c'è. Le risposte dei destinatari stanno nella "
              "stessa coda delle fatture ricevute, che mostra dieci voci: si leggono con list_answers, e finché non "
              "si confermano possono nascondere le fatture. Una fattura ricevuta si può solo rifiutare. "
              "company_id è il PartyID dell'azienda, diverso fra prova e produzione. La chiave "
              "(ApiKey) è solo per uso proprio: un prodotto chiede le credenziali OAuth 2.0 a support@billit.eu e "
              "passa il token con extra['auth_scheme']='bearer'.",
        sandbox=_sandbox(
            "public", url="https://api.sandbox.billit.be/v1", access="signup",
            source=f"{_BILLIT_DOCS}sandbox-vs-production-1", verified_on=_READ,
            signup_url="https://my.sandbox.billit.be/Account/Register",
            notes="Account separato. Peppol, SdI, Chorus Pro e KSeF vanno alle reti di prova; le lettere sono "
                  f"spente. Le email invece partono davvero ({_BILLIT_DOCS}network-environments): usare solo "
                  "indirizzi propri.")),
    "logiq": _hub(
        "logiq", "Logiq", ("NO", "SE", "DK", "EU"), docs="https://www.logiqconnect.com/", docs_verified_on=_READ,
        supports=_EVERYTHING,
        notes="Access point norvegese (EHF e Peppol). Un gestionale si collega con un'API REST o via SFTP, e "
              "nessuna delle due è pubblicata: indirizzo, percorsi e credenziali arrivano col contratto. Si "
              "chiedono da https://www.logiqconnect.com/contact/support.",
        setup_flags=("contract",),
        sandbox=_sandbox(
            "private", access="request", verified_on=_READ,
            source="https://www.logiqconnect.com/resources/insights/"
                   "how-to-set-up-microsoft-dynamics-365-business-central-e-documents-with-logiq",
            notes="La guida per Business Central fa scegliere fra ambiente di prova e di produzione, con "
                  "credenziali date da Logiq a chi ha un contratto. L'indirizzo si chiede a Logiq.")),
    "inexchange": _hub(
        "inexchange", "InExchange", ("SE",), base_url="https://api.inexchange.com/v1/api",
        creds=("api_key", "company_id"), docs=_INEXCHANGE_DOCS, docs_verified_on=_READ, supports=_EVERYTHING,
        extra={
            "auth_scheme": "apikey", "auth_header": "APIKey", "status_path": "/documents/outbound/{id}",
            "status_field": "currentStatus.status", "message_field": "error.message",
            # «Sold» non c'è: chi ha comprato il credito non dice se la fattura è arrivata.
            "status_map": {"Pending": "pending", "PendingInPlatform": "pending", "SentToPlatform": "pending",
                           "Converting": "pending", "ConversionComplete": "pending", "Sent": "pending",
                           "Delivered": "delivered", "ConversionFailed": "rejected", "Stopped": "not_delivered"}},
        endpoints_verified=True, notifications="polling",
        document_states_url=f"{_INEXCHANGE_DOCS}Send%20Invoice/Invoicing/HowSendInvoicesWork",
        access_check=AccessCheck(path="/companies/status", source=f"{_INEXCHANGE_DOCS}ApiReference",
                                 verified_on=_READ),
        inbox=InboxCalls(
            path="/documents/incoming?type=invoice", items="documents", id_field="id", queue=True,
            file_path="/documents/{id}", confirm_path="/documents/handled", confirm_body={"documents": ["{id}"]},
            source=f"{_INEXCHANGE_DOCS}Receive%20invoice/Invoicing/FetchInvoices", verified_on=_READ),
        notes="Rete svedese. Da ottobre 2026 forma un solo gruppo con Maventa. A chi comincia ora il sito "
              "propone l'account di prova di Maventa: per un'integrazione nuova conviene il preset «maventa». "
              "api_key è la chiave di chi integra, company_id l'identificativo (ErpId) con cui l'azienda è "
              "registrata su InExchange: finché la registrazione non è completa i documenti restano in attesa. Per "
              "inviare serve anche extra['document_format'], il nome del formato concordato con InExchange. "
              "Dei documenti arrivati l'elenco non dice da chi vengono né quando, e porta quelli da confermare.",
        setup_flags=("contract",),
        sandbox=_sandbox(
            "public", url="https://testapi.inexchange.se/v1/api", access="request",
            source=f"{_INEXCHANGE_DOCS}ApiTesting", verified_on=_READ,
            notes="La chiave di prova la dà InExchange. L'ambiente è per lo sviluppo e le prove di integrazione: "
                  "InExchange sconsiglia le prove automatiche continue.")),
    "maventa": _hub(
        "maventa", "Maventa (InExchange)", ("FI", "SE", "NO", "DK", "NL", "BE", "DE", "EE", "LV", "IS"),
        base_url="https://ax.maventa.com", creds=("client_id", "client_secret", "vendor_api_key"),
        docs=f"{_MAVENTA_DOCS}api-specification/rest-api/getting-started/", docs_verified_on=_READ,
        supports=_NOTIFIES,
        extra={
            "auth_scheme": "oauth2", "token_path": "/oauth2/token",
            "token_fields": {"scope": "global invoice:send invoice:receive", "vendor_api_key": "{vendor_api_key}"},
            "body_format": "multipart", "upload_path": "/v1/invoices",
            "content_field": "file", "filename_field": "", "company_field": "",
            "id_field": "id", "status_path": "/v1/invoices/{id}", "status_field": "status",
            "notification_id_field": "event_data.invoice_id", "notification_status_field": "event",
            "notification_message_field": "event_data.error_message",
            "status_map": {
                "PENDING": "pending", "DELIVERED": "delivered", "FAILED": "not_delivered",
                "DOCUMENTS.INVOICE.DELIVERED": "delivered", "DOCUMENTS.INVOICE.DELIVERY_CONFIRMED": "delivered",
                "DOCUMENTS.INVOICE.FAILED": "not_delivered"}},
        endpoints_verified=True, notifications="both",
        webhook_docs_url=f"{_MAVENTA_DOCS}integration-guide/integration-tools/webhooks/",
        document_states_url=f"{_MAVENTA_DOCS}integration-guide/invoice-sending/invoice-sending/",
        service_status_url="https://status.visma.com",
        access_check=AccessCheck(path="/oauth2/current", source=_MAVENTA_SPEC, verified_on=_READ),
        idempotency=IdempotencyKey(
            body_field="uuid", repeated="refused",
            source=f"{_MAVENTA_DOCS}integration-guide/invoice-sending/invoice-sending/", verified_on=_READ),
        document_lookup=DocumentLookup(
            path="/v1/invoices?direction=SENT&number={number}&per_page=100", match="number", by="number",
            id_field="id", date_field="date", source=_MAVENTA_SPEC, verified_on=_READ),
        inbox=InboxCalls(
            path="/v1/invoices?direction=RECEIVED&received_at_start={since_at}&received_at_end={until_at}"
                 "&sort=received_at&page={page}&per_page={limit}",
            id_field="id", at_field="received_at", sender_field="sender.name", number_field="number",
            date_field="date", file_path="/v1/invoices/{id}?return_format=PEPPOLBIS30",
            file_accept="application/xml", notification_match={"event": "DOCUMENTS.INVOICE.RECEIVED"},
            notification_id_field="event_data.invoice_id",
            source=f"{_MAVENTA_DOCS}integration-guide/invoice-receiving/", verified_on=_READ),
        notes="Operatore finlandese, da ottobre 2026 unito a InExchange; API invariate. client_id è l'UUID "
              "dell'azienda, client_secret la chiave dell'utente, vendor_api_key la chiave del software "
              "(integrations@maventa.com). Senza un indirizzo elettronico Maventa ripiega su email e stampa. "
              "Una fattura «DELIVERED» è consegnata al canale e può ancora fallire. Le notifiche non sono "
              "firmate: lo stato si rilegge con fetch_status. I ricevuti si elencano una o due volte al giorno e non "
              "hanno un segno di lettura: ognuno si paga la prima volta che si scarica. Si scaricano nel formato "
              "in cui sono stati scritti, se il pacchetto lo legge, altrimenti in Peppol BIS 3.0; gli allegati di uno "
              "convertito li dà fetch_attachments. Le prove ci sono per KSeF e per le aziende registrate in Germania "
              "(dal 17 dicembre 2026). Si risponde su Peppol a chi riceve risposte; una fattura della rete francese "
              "si può solo rifiutare. Il preset «visma», con le stesse credenziali, risponde anche a un'azienda danese "
              "che riceve le risposte solo su Nemhandel.",
        setup_flags=("contract", "oauth2"),
        sandbox=_sandbox(
            "public", url="https://ax-stage.maventa.com", access="request",
            source=f"{_MAVENTA_DOCS}integration-guide/getting-started/", verified_on=_READ,
            signup_url="https://testing.maventa.com/registrations?lang=en",
            notes="Account separato e chiave del software a parte. Peppol è quella di prova; altri operatori, "
                  "email, stampa e consumatori sono simulati. Gli avvisi dell'account partono davvero per email. "
                  "I dati possono essere cancellati: niente dati veri.")),
    "apix": _hub(
        "apix", "Finago Apix", ("FI",), base_url="https://api.apix.fi", docs=_APIX_DOCS, docs_verified_on=_READ,
        creds=("username", "password"), supports=_NO_STATUS_CALL, endpoints_verified=True, notifications="answer",
        access_check=AccessCheck(path="/getcompanyinfo", source=_APIX_DOCS, verified_on=_READ),
        notes="Operatore finlandese (ex Apix Messaging). username e password sono il TransferID e il TransferKey. "
              "Per inviare servono anche extra['software'] ed extra['software_version'], il nome e la versione "
              "dell'interfaccia che chi scrive il programma concorda con Apix. Con loro si concorda anche il formato: "
              "le pagine nominano Finvoice e TEAPPSXML, l'UBL va chiesto. L'esito è nella risposta all'invio: una "
              "chiamata per rileggerlo non è pubblicata. Una fattura può partire anche su carta, a pagamento. Dei "
              "documenti arrivati si vedono quelli del mese in corso e di quello prima."
              " Stanno su https://terminal.apix.fi.",
        setup_flags=("contract",),
        sandbox=_sandbox(
            "public", url="https://test-api.apix.fi", access="request", source=_APIX_DOCS, verified_on=_READ,
            signup_url="https://apix.fi/api/",
            notes="Credenziali di prova gratuite, col modulo del sito. La ricezione di prova sta su "
                  "https://test-terminal.apix.fi.")),
}
