"""Italia: intermediari SdI, canali diretti e canali che non hanno un'API.

Ogni fatto si legge sulla pagina scritta accanto, aperta il 2026-12-26. Dove il
fornitore non pubblica un contratto il preset resta da completare, e la nota dice
che cosa chiedere e a chi.
"""
from __future__ import annotations

from functools import partial

from .model import (
    _PEC_NO_SANDBOX,
    _SDI_SPEC_SOURCE,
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
    _manual,
    _sandbox,
)

#: Il giorno in cui sono state lette le pagine citate qui.
_READ = "2026-12-26"
_tested = partial(_sandbox, verified_on=_READ)

_ARUBA = "https://fatturazioneelettronica.aruba.it/apidoc/docs.html"
_FIC = "https://developers.fattureincloud.it/docs"
_INFOCERT = "https://devportal.infocert.digital/linv"
_OPENAPI = "https://console.openapi.com/oas/en/sdi.openapi.json"
_INVOICETRONIC = "https://invoicetronic.com/en/docs"
_FEA = "https://www.fattura-elettronica-api.it"
_FXT = "https://fatturapertutti.it/Portals/1/Demo%20api%20fxt%20V1_3_21.html"
_SDI_DOCS = "https://www.fatturapa.gov.it/it/norme-e-regole/DocumentazioneSDI/"

#: La chiave con cui Fatture in Cloud firma le notifiche, com'è pubblicata su
#: https://developers.fattureincloud.it/docs/webhooks/notifications/.
_FIC_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE/RoHIjgY7hfXfY5p/Jy+K/FguMZ4
3TvZ9t4eN7+kxQ0MJzKtowv4CcYTFqrBm7hMB5ZWKnqLz24D6lQjSL0Ysw==
-----END PUBLIC KEY-----
"""

#: Gli stati di Legalinvoice HUB, fra privati e verso la pubblica amministrazione.
#: ``ATTESTAZIONE_TRASMISSONE_FATTURA`` è scritto così nella loro documentazione.
_INFOCERT_STATES = {
    "IMPORTATO": "pending", "IN_VALIDAZIONE": "pending", "VALIDATO": "pending", "FIRMATO": "pending",
    "DA INVIARE": "pending", "INVIATO": "pending", "AVVENUTA_CONSEGNA": "pending",
    "SCARTATO": "rejected", "SCARTATO_SDI": "rejected", "SCARTATO_DEST": "rejected",
    "ERR_FIRMA": "error", "ERRORE_CONSEGNA": "error",
    "CONSEGNATO_DEST": "delivered",
    "MANCATA_CONSEGNA": "not_delivered", "ATTESTAZIONE_TRASMISSONE_FATTURA": "not_delivered",
    "ACCETTATO_DEST": "accepted", "SCADUTO": "accepted",
}
_OPENAPI_STATES = {
    "waiting": "pending", "quarantena": "pending", "invoice-error": "error", "rejected": "rejected",
    "delivered": "delivered", "delivered-pa": "delivered", "not-delivered": "not_delivered",
    "accepted-pa": "accepted", "rejected-pa": "rejected", "deadline-terms": "accepted",
}
#: ``latest_state`` è vuoto finché SdI non ha risposto.
_INVOICETRONIC_STATES = {
    "": "pending", "Inviato": "pending", "Consegnato": "delivered", "NonConsegnato": "not_delivered",
    "Scartato": "rejected", "AccettatoDalDestinatario": "accepted",
    "RifiutatoDalDestinatario": "rejected", "DecorrenzaTermini": "accepted",
    "ImpossibilitaDiRecapito": "not_delivered", "AttestazioneTrasmissioneFattura": "not_delivered",
}
_FEA_STATES = {
    "PREN": "submitted", "INVI": "pending", "ERRO": "rejected", "CONS": "delivered",
    "NONC": "not_delivered", "ACCE": "accepted", "RIFI": "rejected", "DECO": "accepted",
}

PRESETS: dict[str, ProviderPreset] = {
    # ── Contratto pubblico, seguito per intero ─────────────────────────
    "aruba": ProviderPreset(
        key="aruba", name="Aruba Fatturazione Elettronica", countries=("IT",),
        transport="aruba", kind="sdi_intermediary", renderer="fatturapa",
        credentials=("username", "password"), supports=("send", "status", "receive", "notify"),
        base_url="https://ws.fatturazioneelettronica.aruba.it",
        auth_url="https://auth.fatturazioneelettronica.aruba.it",
        docs_url=_ARUBA, docs_verified_on=_READ, endpoints_verified=True,
        notes="Adattatore dedicato: accesso, invio, stato, fatture ricevute, ricevute di "
              "SdI, esito committente. L'accesso ha un host suo, "
              "che si cambia con extra['auth_url']. I servizi web sono per le utenze "
              "Premium (o le utenze base collegate con delega). Un file fino a 5 MB, con "
              "Aruba PEC S.p.A. come trasmittente (§7.1): il motore lo fa da sé, chi "
              "renderizza a mano passa transmitter=transport.transmitter. "
              "Dal 13/04/2026 ogni account ha un tier, da 60 a 30.000 richieste l'ora; "
              "con un tier non vale il limite sull'invio. Oltre il limite risponde 429 "
              "e ogni nuovo tentativo allunga il blocco: fermarsi un'ora. Le notifiche "
              "arrivano da 46.37.19.5, 46.37.19.6, 62.149.180.5, 62.149.180.6 e "
              "217.61.9.4, con la chiave scelta durante l'accreditamento. "
              "Fatture ricevute: un'utenza Premium indica in company_id la partita IVA di "
              "chi riceve. received_at è il giorno in cui Aruba ha recepito la fattura. "
              "L'elenco e ogni file contano fra le 12 ricerche al minuto: received, arrivato "
              "al limite, aspetta un minuto e riprende. Niente segna una fattura come letta: "
              "chi legge spesso indica since. La callback createInvoice porta la fattura già "
              "col suo file. L'esito committente vale per le fatture alla pubblica "
              "amministrazione (FPA12), entro 15 giorni.",
        notifications="both", webhook_docs_url=_ARUBA,
        webhook_signature=WebhookSignature(
            header="Authorization", algorithm="shared-secret", source=_ARUBA, verified_on=_READ),
        rate_limits=(
            RateLimit(requests=1, per="minute", scope="accesso, per IP",
                      source=_ARUBA, verified_on=_READ),
            RateLimit(requests=30, per="minute", scope="invio senza tier, per IP",
                      source=_ARUBA, verified_on=_READ),
            RateLimit(requests=12, per="minute", scope="ogni ricerca, per IP",
                      source=_ARUBA, verified_on=_READ),
            RateLimit(requests=60, per="hour", scope="per account col tier 0",
                      source=_ARUBA, verified_on=_READ),
            RateLimit(requests=10_000, per="year", scope="per account col tier 0",
                      source=_ARUBA, verified_on=_READ),
        ),
        **_tested(
            "public", url="https://demows.fatturazioneelettronica.aruba.it",
            auth_url="https://demoauth.fatturazioneelettronica.aruba.it",
            access="request",
            source=_ARUBA,
            notes="Ambiente Demo con funzioni equivalenti alla produzione, accessibile "
                  "«solo temporaneamente, tramite uno specifico accreditamento» "
                  "chiesto ad Aruba. Solo in Demo c'è il simulatore SdI: "
                  "POST /services/sdisimulator/notificationOut genera la notifica "
                  "chiesta (NS, MC, AT, RC, NE_EC01, NE_EC02, DT) su una fattura "
                  "caricata, /services/sdisimulator/invoiceIn una fattura passiva "
                  "(ArubaTransport.simulate_sdi_notification e simulate_received_invoice).",
        ),
    ),
    "fattureincloud": ProviderPreset(
        key="fattureincloud", name="Fatture in Cloud (TeamSystem)", countries=("IT",),
        transport="fattureincloud_xml", kind="accounting_platform", renderer="fatturapa",
        credentials=("api_key", "company_id"), supports=("send", "status", "receive"),
        base_url="https://api-v2.fattureincloud.it",
        docs_url="https://developers.fattureincloud.it/", docs_verified_on=_READ,
        endpoints_verified=True,
        notes="L'API riceve i dati della fattura e scrive lei la FatturaPA: un XML già "
              "pronto non si può mandare "
              f"({_FIC}/guides/externally-generated-xml/). Il trasporto crea il "
              "documento, rilegge l'XML che ne esce, lo confronta con la fattura e lo "
              "manda a SdI solo se coincide. Il file da conservare è quello, in "
              "result.raw['xml']. Le notifiche portano solo gli id: lo stato si legge "
              "con fetch_status. Le fatture ricevute sono in due sezioni, da registrare "
              "(pending/…) e registrate, e received le legge tutte e due. Si registrano solo "
              f"nel pannello ({_FIC}/guides/pending-documents/), e da registrata la stessa "
              "fattura ha un altro identificativo: si riconosce da chi l'ha emessa, dal "
              "numero e dalla data. Serve il permesso received_documents:r. received aspetta "
              "che passi il limite dei cinque minuti, e alla quota dell'ora si ferma. Le "
              "ricevute di SdI non si scaricano.",
        notifications="both", webhook_docs_url=f"{_FIC}/webhooks/notifications/",
        webhook_signature=WebhookSignature(
            header="Authorization", algorithm="jwt-es256", prefix="Bearer ",
            public_key=_FIC_PUBLIC_KEY, issuer="https://api-v2.fattureincloud.it",
            source=f"{_FIC}/webhooks/notifications/", verified_on=_READ),
        rate_limits=(
            RateLimit(requests=300, per="minute", every=5, scope="per azienda",
                      source=f"{_FIC}/basics/limits-and-quotas/", verified_on=_READ),
            RateLimit(requests=1_000, per="hour", scope="per azienda e applicazione pubblica",
                      source=f"{_FIC}/basics/limits-and-quotas/", verified_on=_READ),
            RateLimit(requests=40_000, per="month", scope="per azienda e applicazione pubblica",
                      source=f"{_FIC}/basics/limits-and-quotas/", verified_on=_READ),
        ),
        access_check=AccessCheck(
            path="/c/{company_id}/company/info",
            source="https://github.com/fattureincloud/openapi-fattureincloud/blob/master/openapi.yaml",
            verified_on=_READ),
        **_tested(
            "credentials", source=f"{_FIC}/guides/e-invoice-management/",
            credential=SandboxCredential(
                parameter="options.dry_run", value=True, place="body", request="/e_invoice/send",
                confirm=True, source=f"{_FIC}/guides/e-invoice-management/", verified_on=_READ),
            notes="Nessun indirizzo a parte. In prova la chiamata che manda a SdI porta "
                  "options.dry_run: Fatture in Cloud fa i suoi controlli e non spedisce. Il "
                  "documento resta nell'account col suo numero, quindi serve un'azienda di "
                  f"prova, come consiglia la documentazione ({_FIC}/developer-account/). "
                  "La fatturazione elettronica dev'essere attiva, e l'invio c'è solo sui "
                  "piani a pagamento.",
        ),
    ),
    "infocert": _hub(
        "infocert", "InfoCert Legalinvoice HUB", "IT", kind="sdi_intermediary",
        renderer="fatturapa", base_url="https://api.infocert.digital/einvoicing/sdigate/v1",
        docs=f"{_INFOCERT}/documentation/sdigate", docs_verified_on=_READ, endpoints_verified=True,
        supports=("send", "status", "receive", "notify"),
        extra={"upload_path": "/documents/invoices", "status_path": "/documents/invoices/{id}",
               "auth_scheme": "apikey", "auth_header": "x-api-key",
               "content_field": "attachment.attachment", "filename_field": "attachment.nome",
               "company_field": "", "id_field": "requestId",
               "status_field": "datiProcesso.stato",
               "sdi_id_field": "datiProcesso.identificativoSdi",
               "message_field": "datiProcesso.erroreSdi", "status_map": _INFOCERT_STATES,
               "notification_status_field": "stato",
               "notification_match": {"action": "INVOICE_STATUS_UPDATING"}},
        notes="Di Tinexta Infocert. L'invio è asincrono: risponde con un requestId, e lo "
              "stato si legge con quello. Il motivo di uno scarto di SdI è nel messaggio; "
              "quello di un file respinto prima di SdI in datiProcesso.erroreValidazione, "
              "dentro TransportStatus.raw. Le notifiche non hanno una firma documentata e "
              "portano in resourceId un altro identificativo della fattura: si passa a "
              "fetch_status, e raw['datiProcesso']['requestId'] dice di quale invio si parla. "
              "Prova e produzione hanno chiavi diverse. L'elenco delle fatture ricevute è di "
              "tutto l'account: con company_id (partita IVA e codice fiscale separati da una "
              "virgola, e non il companyId di InfoCert) restano quelle dell'azienda. Di un lotto "
              "c'è una voce per fattura e il file è sempre quello intero: stesso sdi_id, stesso "
              "file. La notifica di una fattura arrivata (NEW_PASSIVE_INVOICE) ne porta "
              "l'identificativo e non la data, che dà fetch_received. send_response manda "
              "l'esito committente, solo per la pubblica amministrazione. InfoCert non segna che "
              "cosa è già stato letto, quindi confirm non c'è: si riparte da since.",
        notifications="both", webhook_docs_url=f"{_INFOCERT}/summary/3/4/webhook",
        document_states_url=f"{_INFOCERT}/summary/3/1/active-cycleb2b-b2c-invoice-status",
        access_check=AccessCheck(path="/companies", source=f"{_INFOCERT}/documentation/sdigate",
                                 verified_on=_READ),
        inbox=InboxCalls(
            path="/documents/invoices/passive?data_inizio_ricezione={since}&indice_pagina={page}"
                 "&oggetti_per_pagina={limit}",
            file_path="/documents/invoices/{id}/content?contentType=original", file_field="attachment",
            items="data", first_page=0, page_size=20, id_field="datiProcesso.invoiceId",
            filename_field="datiProcesso.nomeFile", at_field="datiProcesso.dataRicezione", utc_offset=1,
            sender_field="datiFattura.partitaIvaEmittente", number_field="datiFattura.numeroDocumento",
            date_field="datiFattura.dataFattura", sdi_id_field="datiProcesso.identificativoSdi",
            notification_match={"type": "INVOICE", "action": "NEW_PASSIVE_INVOICE"},
            notification_id_field="resourceId",
            source=f"{_INFOCERT}/documentation/sdigate", verified_on=_READ),
        evidence=EvidenceCalls(path="/documents/invoices/{id}/notices",
                               source=f"{_INFOCERT}/documentation/sdigate", verified_on=_READ),
        responses=ResponseCalls(
            path="/documents/invoices/{id}/outcome", words={"accepted": "accettato", "refused": "rifiutato"},
            body={"esito": "{word}", "descrizione": "{note}"},
            source=f"{_INFOCERT}/documentation/sdigate", verified_on=_READ),
        sandbox=_tested(
            "public", url="https://apisit.infocert.digital/einvoicing/sdigate/v1", access="request",
            source=f"{_INFOCERT}/summary/2/3/application-environment",
            notes="È l'ambiente «Integration», per le prove dall'inizio alla fine. Ce n'è un "
                  "secondo, https://apistage.infocert.digital/einvoicing/sdigate/v1, «only "
                  "for some scenarios/clients». La chiave la dà InfoCert.")),
    "openapi_it": _hub(
        "openapi_it", "OpenAPI.it Fatturazione", "IT", kind="sdi_intermediary",
        renderer="fatturapa", base_url="https://sdi.openapi.it",
        docs="https://console.openapi.com/apis/sdi/documentation", docs_verified_on=_READ,
        endpoints_verified=True, supports=("send", "status", "receive", "notify"),
        extra={"upload_path": "/invoices", "status_path": "/invoices/{id}",
               "body_format": "xml", "status_field": "marking", "sdi_id_field": "sdi_file_id",
               "status_map": _OPENAPI_STATES, "notification_status_field": "data.notification.type",
               "notification_id_field": "data.notification.invoice_uuid",
               "notification_match": {"event": "customer-notification"}},
        notes="API pubblica a consumo, con un token dalla console. Prima dell'invio il "
              "codice fiscale va registrato (/business_registry_configurations). Le "
              "notifiche SdI arrivano al callback configurato, con l'intestazione scelta "
              "da chi lo configura (auth_header): la specifica non dice con precisione "
              "come la rimanda, quindi valgono come avviso. Dal 01/01/2027 la "
              "conservazione costa 30 euro l'anno per codice fiscale. Per ricevere, l'azienda "
              "registra il codice destinatario JKKZDGR sul sito dell'Agenzia delle Entrate e si "
              "configura il callback supplier-invoice (POST /api_configurations, che ogni volta "
              "sostituisce la configurazione di prima). Con company_id si leggono solo le "
              "fatture di quell'azienda: partita IVA e codice fiscale, separati da una virgola. "
              "Lo scarico di un file si paga, in qualunque formato: chi rilegge un periodo "
              "guarda prima, con list_received, quali fatture gli mancano. confirm non c'è: "
              "downloaded è vero anche per una fattura soltanto annunciata al callback.",
        notifications="both", webhook_docs_url="https://console.openapi.com/apis/sdi/documentation",
        access_check=AccessCheck(path="/business_registry_configurations", source=_OPENAPI,
                                 verified_on=_READ),
        inbox=InboxCalls(
            path="/invoices?type=1&page={page}&itemsPerPage={limit}&createdAt[after]={since_at}",
            file_path="/invoices_download/{id}", file_accept="application/octet-stream",
            items="data", id_field="uuid", more_field="hasMore", page_size=30,
            filename_field="sdi_file_name", at_field="created_at",
            sender_field="sender.business_vat_number_code", sdi_id_field="sdi_file_id",
            notification_match={"event": "supplier-invoice"},
            notification_id_field="data.invoice.uuid", source=_OPENAPI, verified_on=_READ),
        evidence=EvidenceCalls(path="/invoices_notifications/{id}", file_accept="application/xml",
                               source=_OPENAPI, verified_on=_READ),
        sandbox=_tested(
            "public", url="https://test.sdi.openapi.it", access="signup", source=_OPENAPI,
            notes="Gratuita («completely free of charge»), con un token di prova dalla "
                  "console. Gli esiti si provocano con POST /simulate/{tipo}, che esiste "
                  "solo qui: customer-notification cambia lo stato di una fattura (NS, RC, "
                  "MC, NE, DT, AT) e chiama il callback, supplier-invoice fa arrivare una "
                  "fattura passiva. La conservazione non si può attivare.")),
    "invoicetronic": _hub(
        "invoicetronic", "Invoicetronic", "IT", kind="sdi_intermediary",
        renderer="fatturapa", base_url="https://api.invoicetronic.com/v1",
        docs=f"{_INVOICETRONIC}/", docs_verified_on=_READ, endpoints_verified=True,
        supports=("send", "status", "receive"),
        extra={"upload_path": "/send", "status_path": "/send/{id}", "auth_scheme": "basic",
               "content_field": "payload", "filename_field": "file_name", "company_field": "",
               "extra_fields": {"encoding": "Base64"}, "sdi_id_field": "identifier",
               "status_field": "latest_state", "status_map": _INVOICETRONIC_STATES},
        notes="API pubblica, con firma .p7m a richiesta. La chiave va come nome utente "
              "dell'autenticazione Basic, con la password vuota. Il nome del file deve "
              "seguire le regole di SdI, non può cominciare per IT01180680397 e non si "
              "può riusare. La notifica dice quale risorsa è cambiata: lo stato si legge "
              "con fetch_status, il motivo di uno scarto con GET /update?send_id=. "
              "Con company_id si leggono solo le fatture ricevute di quell'azienda: la partita "
              "IVA, il codice fiscale o il numero che ha in Invoicetronic. Un'azienda non ancora "
              "registrata lì non riceve: le sue fatture restano in attesa. Scaricare una fattura "
              "la segna come letta (is_read), e chi si ferma prima di averla salvata la ritrova "
              "con since, senza confirm. Al limite delle letture received aspetta e riprende. "
              "Il primo scarico di una fattura o di una notifica di SdI "
              "conta un'operazione; finite le operazioni risponde 403, e la chiave resta buona. "
              "fetch_evidence legge gli aggiornamenti della fattura, che poi mancano a chi li "
              "chiede con unread=true. Le fatture ricevute restano due anni.",
        notifications="both", webhook_docs_url=f"{_INVOICETRONIC}/webhooks/",
        service_status_url="https://status.invoicetronic.com",
        webhook_signature=WebhookSignature(
            header="Invoicetronic-Signature", algorithm="hmac-sha256", encoding="hex",
            signature_field="v1", timestamp_field="t", signed_content="{timestamp}.{body}",
            source=f"{_INVOICETRONIC}/webhooks/", verified_on=_READ),
        idempotency=IdempotencyKey(header="Idempotency-Key", source=f"{_INVOICETRONIC}/idempotency/",
                                   verified_on=_READ),
        rate_limits=tuple(
            RateLimit(requests=requests, per=per, scope=scope,
                      source=f"{_INVOICETRONIC}/ratelimiting/", verified_on=_READ)
            for requests, per, scope in (
                (100, "second", "per utente"), (2_000, "minute", "per utente"),
                (100_000, "day", "per utente"),
                (180, "minute", "letture di send, update, receive e log, per utente"))),
        access_check=AccessCheck(path="/status", source="https://api.invoicetronic.com/v1/docs",
                                 verified_on=_READ),
        inbox=InboxCalls(
            path="/receive?page={page}&page_size={limit}&last_update_from={since_at}", page_size=200,
            file_path="/receive/{id}?include_payload=true", file_field="payload", marks_on_read=True,
            filename_field="file_name", at_field="last_update", sender_field="prestatore",
            number_field="documents.0.number", date_field="documents.0.date", sdi_id_field="identifier",
            confirmed_field="is_read", notification_match={"Endpoint": "receive", "Method": "POST"},
            notification_id_field="ResourceId", source=f"{_INVOICETRONIC}/polling/", verified_on=_READ),
        evidence=EvidenceCalls(path="/update/{id}/notification", source=f"{_INVOICETRONIC}/notifiche/",
                               verified_on=_READ),
        document_lookup=DocumentLookup(
            path="/send?file_name={filename}", match="file_name", by="filename",
            source="https://api.invoicetronic.com/v1/docs", verified_on=_READ),
        sandbox=_tested(
            "credentials", access="signup", source=f"{_INVOICETRONIC}/sandbox/",
            credential=SandboxCredential(
                credential="api_key", prefix="ik_test_", live_prefix="ik_live_",
                source=f"{_INVOICETRONIC}/apikeys/", verified_on=_READ),
            notes="Sandbox gratuita alla registrazione, scelta dalla chiave di prova. «No "
                  "test invoice is sent or received from the SDI»: gli esiti sono simulati "
                  "ogni ora, al minuto 30, con i codici destinatario riservati SBXRC00, "
                  "SBXMC00 e SBXNS00 per forzarli. Uno scarto simulato porta sempre 00404, "
                  "un file illeggibile 00200. Niente controllo dei duplicati, firma con un "
                  "certificato di prova. Le fatture inviate restano 15 giorni, quelle "
                  "ricevute 24 ore.")),
    "fattura_elettronica_api": _hub(
        "fattura_elettronica_api", "Fattura Elettronica API", "IT",
        kind="sdi_intermediary", renderer="fatturapa",
        base_url="https://fattura-elettronica-api.it/ws2.0/prod",
        creds=("username", "password"), docs=f"{_FEA}/documentazione/", docs_verified_on=_READ,
        endpoints_verified=True, supports=("send", "status", "receive", "notify"),
        extra={"upload_path": "/fatture", "status_path": "/fatture/{id}", "auth_scheme": "basic",
               "body_format": "xml", "sdi_id_field": "sdi_identificativo",
               "status_field": "sdi_stato", "message_field": "sdi_messaggio",
               "status_map": _FEA_STATES, "notification_status_field": "fattura.sdi_stato",
               "notification_id_field": "fattura.id",
               "notification_match": {"event": "fattura-aggiornamento"}},
        notes="Di ITALA Tecnologia Informatica S.r.l. Utente e password sono client_id e "
              "client_secret, nell'area riservata alla voce «scheda personale». Il "
              "servizio riscrive la sezione DatiTrasmissione: il file trasmesso, da "
              "conservare, è nel campo sdi_fattura della risposta. L'elenco delle fatture "
              "tiene il conto delle novità non lette, quindi dopo un esito sconosciuto si "
              "controlla nel gestionale. Le notifiche portano il token scelto lì e si "
              "leggono nel formato v2, quello degli account nuovi: il v1 manda un elenco, e "
              "si cambia nel gestionale. Le fatture ricevute portano il file già nell'elenco e "
              "nella notifica, e di un elenco v1 le legge parse_received_all. Con company_id, la "
              "partita IVA di un'azienda dell'account, si leggono solo le sue. received_at è la "
              "data dell'ultimo aggiornamento, la sola pubblicata: di una fattura caricata a mano "
              "o chiesta con una richiesta massiva (M o R in raw['origine']) può non essere "
              "quella di SdI. Che cosa segna una novità come letta non è pubblicato, quindi "
              "confirm non c'è: si riparte da since. fetch_evidence dà la notifica di SdI che il "
              "servizio tiene: è una, e la documentazione non dice quale se SdI ne ha mandate di "
              "più.",
        notifications="both", webhook_docs_url=f"{_FEA}/documentazione/",
        document_states_url=f"{_FEA}/documentazione/",
        webhook_signature=WebhookSignature(
            header="Authorization", algorithm="shared-secret", prefix="Bearer ",
            source=f"{_FEA}/documentazione/", verified_on=_READ),
        access_check=AccessCheck(path="/aziende?per_page=1",
                                 source=f"{_FEA}/docs/fattura-elettronica-api.yaml", verified_on=_READ),
        inbox=InboxCalls(
            path="/fatture?solo_ricezioni=true&per_page={limit}&page={page}&date_from={since_at}",
            file_path="/fatture/{id}", file_field="sdi_fattura_base64", only={"ricezione": "1"},
            page_size=50, time_format="%Y-%m-%d %H:%M:%S", filename_field="sdi_nome_file",
            at_field="sdi_data_aggiornamento", at_format="%Y-%m-%d %H:%M:%S", utc_offset=1,
            number_field="numero_documento", date_field="data_documento",
            sdi_id_field="sdi_identificativo",
            notification_match={"event": "fattura-ricezione"}, notification_id_field="fattura.id",
            source=f"{_FEA}/docs/fattura-elettronica-api.yaml", verified_on=_READ),
        evidence=EvidenceCalls(
            path="/fatture/{id}/notifica", not_yet=(404,),
            source=f"{_FEA}/docs/fattura-elettronica-api.yaml", verified_on=_READ),
        sandbox=_tested(
            "public", url="https://fattura-elettronica-api.it/ws2.0/test", access="signup",
            source=f"{_FEA}/faq/",
            notes="Basta registrarsi per lavorare in modalità di test; l'abbonamento serve "
                  "per la produzione. Permette di simulare gli invii e provare i webhook "
                  "«senza trasmettere documenti reali allo SDI».")),

    # ── Intermediari col contratto riservato ai clienti ────────────────
    "fiscozen": _hub(
        "fiscozen", "Fiscozen", "IT", kind="sdi_intermediary", renderer="fatturapa",
        docs="https://www.fiscozen.it/", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        extra={"upload_path": "/invoices", "content_field": "xml", "auth_scheme": "bearer"},
        notes="Consulenza fiscale per partite IVA individuali, con un suo programma di "
              "fatturazione che trasmette a SdI. Il sito non parla di API né di file XML "
              "da caricare. Chiedere all'assistenza se c'è un accesso per software di "
              "terzi: base_url e nomi dei campi vanno poi in `extra`. Renderizzare "
              "FatturaPA, non UBL.",
        sandbox=_tested(
            "unknown", source="https://www.fiscozen.it/faq/",
            notes="Nessuna pagina pubblica parla di un ambiente di prova.")),
    "zucchetti": ProviderPreset(
        key="zucchetti", name="Zucchetti Digital Hub", countries=("IT",),
        transport="zucchetti", kind="sdi_intermediary", renderer="fatturapa",
        credentials=("api_key",), supports=("send", "status", "receive"), docs_verified_on=_READ,
        docs_url="https://www.zucchetti.it/it/cms/soluzioni/obblighi-normativi/fatturazione-elettronica/"
                 "digital-hub/fatturazione-elettronica-aziende-descrizione.html",
        notes="base_url è quello della propria installazione di Digital Hub. La "
              "documentazione del Web Service la consegna un commerciale o un partner "
              "Zucchetti: i percorsi di questo adattatore non stanno in nessuna pagina "
              "pubblica e vanno confrontati con quella. Una guida Zucchetti del 2022 parla di "
              "un servizio con WSDL, nome utente, password e Company Id "
              "(https://help.gestionale1.it/ad/main_quick_support/media/g1_emissione_fe.pdf), "
              "mentre qui si chiama un'API REST con una chiave: farsi dire quale dei due c'è.",
        **_tested(
            "private", access="request",
            source="https://www.zucchetti.it/it/cms/soluzioni/obblighi-normativi/fatturazione-elettronica/"
                   "digital-hub/fatturazione-elettronica-aziende-descrizione.html",
            notes="L'ambiente di test di Digital Hub si chiede al commerciale o al partner, "
                  "con ragione sociale, partita IVA, codice fiscale e un referente. Le "
                  "credenziali arrivano per email."),
    ),
    "notartel": _hub(
        "notartel", "Notartel", "IT", kind="sdi_intermediary", renderer="fatturapa",
        creds=("username", "password"), extra={"auth_scheme": "basic"},
        docs="https://neonotai.notartel.it/prodotti/", docs_verified_on=_READ,
        notes="FatturaOnline, riservato ai notai. La pagina lo dice «integrabile con "
              "software gestionali» senza pubblicare il contratto: chiedere a Notartel "
              "base_url, percorsi e nomi dei campi.",
        setup_flags=("contract",),
        sandbox=_tested("unknown", source="https://neonotai.notartel.it/prodotti/",
                        notes="Nessuna pagina pubblica parla di un ambiente di prova.")),
    "wolters_kluwer": _hub(
        "wolters_kluwer", "Genya Fattura Smart (Wolters Kluwer)", "IT",
        kind="sdi_intermediary", renderer="fatturapa", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        docs="https://assets.contenthub.wolterskluwer.com/api/public/content/"
             "2599468-software-genya-fattura-smart-f7afc386b4?v=86008647",
        notes="Fattura SMART oggi si chiama Genya Fattura Smart: è il portale collegato a "
              "Genya, il programma degli studi commercialisti. La scheda del prodotto non "
              "parla di API: chiedere a Wolters Kluwer se c'è un accesso per software di "
              "terzi.",
        sandbox=_tested(
            "unknown",
            source="https://assets.contenthub.wolterskluwer.com/api/public/content/"
                   "2599468-software-genya-fattura-smart-f7afc386b4?v=86008647",
            notes="La scheda del prodotto non parla di un ambiente di prova.")),
    "agyo": _hub(
        "agyo", "TeamSystem Digital Invoice (ex Agyo)", "IT", kind="sdi_intermediary",
        renderer="fatturapa", docs="https://www.teamsystem.com/store/ts-digital-invoice/",
        docs_verified_on=_READ, supports=("send", "status", "receive"),
        notes="Agyo oggi si chiama TeamSystem Digital Invoice. Il portale per "
              "sviluppatori, https://development.teamsystem.com/, si apre solo con un "
              "account: chiedere a TeamSystem il contratto dell'API, base_url e nomi dei "
              "campi. Le condizioni generali vogliono riservata la documentazione delle API "
              "(https://tc.teamsystem.com/TSDigital.pdf, art. 9.5).",
        setup_flags=("contract",),
        sandbox=_tested(
            "unknown", source="https://www.teamsystem.com/store/ts-digital-invoice/",
            notes="La documentazione sta dietro l'accesso al portale per sviluppatori: "
                  "chiedere lì se c'è un ambiente di prova.")),
    "namirial": _hub(
        "namirial", "Namirial", "IT", kind="sdi_intermediary", renderer="fatturapa",
        docs="https://partner.namirial.it/fatturazione-elettronica/", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        missing_adapter="il servizio per i partner è SOAP («WebService Fattura Elettronica Attiva» e "
                        "«Passiva», su NamirialArchive) e il contratto non è pubblicato",
        notes="API, SDK e indirizzi si ricevono diventando partner. I servizi sono due, uno per le "
              "fatture emesse e uno per quelle ricevute: chiedere il WSDL di entrambi. Il "
              "26/12/2026 il sito dei documenti (confluence.namirial.com) non risponde. Le versioni "
              "in uso stanno in https://status.namirial.com/maintenance/1155046. Conservazione a "
              "norma inclusa nell'offerta.",
        setup_flags=("contract",), service_status_url="https://status.namirial.com/",
        sandbox=_tested(
            "private", access="request",
            source="https://partner.namirial.it/fatturazione-elettronica/",
            notes="Compreso nel programma per i partner, che consegna gli indirizzi: "
                  "«Simula la ricezione, l’invio e la creazione di fatture».")),
    "credemtel": _hub(
        "credemtel", "Credemtel", "IT", kind="sdi_intermediary", renderer="fatturapa",
        docs="https://www.credemtel.it/", docs_verified_on=_READ,
        notes="Intermediario del gruppo Credem. Il 26/12/2026 il sito risponde con pagine "
              "vuote; l'unico documento leggibile è del 2014 e parla di scambio via SFTP "
              "(https://www.credemtel.it/library/Documenti/WP_FatturaPA.pdf). Chiedere se "
              "il servizio è attivo e con quale contratto tecnico.",
        setup_flags=("contract",),
        sandbox=_tested("unknown", source="https://www.credemtel.it/library/Documenti/WP_FatturaPA.pdf",
                        notes="Il documento non parla di un ambiente di prova.")),
    "passepartout": _hub(
        "passepartout", "Passepartout", "IT", kind="accounting_platform", renderer="fatturapa",
        docs="https://www.passepartout.net/funzioni/gestionale-fatturazione-elettronica",
        docs_verified_on=_READ, supports=("send", "status", "receive"),
        notes="Gestionale (Mexal, Passcom) con SdI integrato. Le WebAPI rispondono "
              "sull'installazione del cliente e il manuale è nell'area riservata: "
              "chiedere a Passepartout o al rivenditore base_url e nomi dei campi.",
        setup_flags=("contract",),
        sandbox=_tested(
            "unknown", source="https://www.passepartout.net/funzioni/gestionale-fatturazione-elettronica",
            notes="Nessuna pagina pubblica parla di un ambiente di prova.")),
    "libero_sifattura": _hub(
        "libero_sifattura", "Libero SiFattura", "IT", kind="sdi_intermediary",
        renderer="fatturapa", creds=("username", "password"),
        docs="https://info.libero.it/contratti/libero-sifattura/", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        notes="Servizio di Italiaonline. Le condizioni parlano di caricamento del file XML "
              "e di «interrogazione di web service», ma il contratto tecnico non è "
              "pubblico: chiedere base_url, credenziali e percorso di invio.",
        sandbox=_tested("unknown", source="https://info.libero.it/contratti/libero-sifattura/",
                        notes="Le condizioni non parlano di un ambiente di prova.")),
    "fattura_per_tutti": _hub(
        "fattura_per_tutti", "Fattura per tutti", "IT", kind="sdi_intermediary",
        renderer="fatturapa", docs="https://fatturapertutti.it/supporto/le-api-di-fatturapertutti",
        docs_verified_on=_READ, base_url="https://api.fatturapertutti.it", creds=("api_key", "password"),
        supports=("send", "status", "receive"), notifications="polling", endpoints_verified=True,
        extra={"status_items": "statoDoc", "status_latest_by": "dataStato", "message_field": "note",
               "status_map": {"aperto": "pending", "chiuso": "pending", "firmato": "pending",
                              "consegnato": "delivered", "accettato": "accepted", "decorrenza termine": "accepted",
                              "scartato": "rejected"}},
        document_states_url="https://fatturapertutti.it/supporto/le-api-di-fatturapertutti",
        rate_limits=(RateLimit(requests=100, per="minute", source=_FXT, verified_on=_READ),),
        notes="Prende la FatturaPA in XML, la firma e la trasmette a SdI: un file già firmato no. L'API vuole "
              "chiave e password dentro l'indirizzo di ogni chiamata e non dà un altro modo: il pacchetto le tiene "
              "fuori da errori, eventi e registri, ma un proxy che salva gli indirizzi le vede. Le credenziali si "
              "creano da soli nella console: Gestione, «Canali & Applicazioni», canale fxtBox SDK. L'invio non dà un "
              "identificativo: una fattura si ritrova per data e numero. Il file consegnato lo «interpreta, converte, "
              "controlla» prima di mandarlo a SdI: quello da conservare è il suo, e lo dà fetch_evidence. La pagina "
              "delle API non chiude l'elenco degli stati («ecc..»): una parola nuova si legge in sdi_status, con stato "
              "unknown. Le ricevute di SdI le racconta a parole e non dà il loro file.",
        sandbox=_tested(
            "private", access="request", source="https://fatturapertutti.it/Sviluppatori-e-Softwarehouse",
            notes="Il fornitore dichiara una sandbox completa e gratuita, con «test "
                  "illimitati». La pagina non dice l'indirizzo né come si attiva: "
                  "chiederlo al fornitore. All'indirizzo delle API «le richieste effettuate sono reali».")),
    "fatturaelettronica_app": _hub(
        "fatturaelettronica_app", "FatturaElettronica APP", "IT",
        kind="accounting_platform", renderer="fatturapa",
        docs="https://www.fatturaelettronica-app.it/", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        notes="Di Tek01 S.r.l. Il sito non parla di API: chiedere all'assistenza "
              "(https://intercom.help/fatturaelettronica-app/it/) se c'è un accesso per "
              "software di terzi e con quale piano.",
        sandbox=_tested("unknown", source="https://www.fatturaelettronica-app.it/",
                        notes="Nessuna pagina pubblica parla di un ambiente di prova.")),
    "fattura24": _hub(
        "fattura24", "Fattura24", "IT", kind="accounting_platform", renderer="fatturapa",
        docs="https://www.fattura24.com/api/introduzione/", docs_verified_on=_READ,
        supports=("send",),
        missing_adapter="l'API crea il documento dentro l'account, da un formato suo, e non lo "
                        "trasmette a SdI",
        notes="Non trasmette a SdI una fattura preparata altrove. La documentazione dice che "
              "l'API «NON consente l'invio automatico allo SdI» "
              "(https://www.fattura24.com/api/crea-fattura-elettronica/). Per il regolamento "
              "(https://www.fattura24.com/documentazione-legale/regolamento-api/) l'utente entra "
              "in Fattura24 e invia le fatture a mano, una per una (§3.1), e degli esiti di SdI "
              "non riceve avviso (§3.4). Un adattatore darebbe per inviata una fattura ferma "
              "nell'account: per questo non c'è. L'API si può usare solo da un software "
              "dell'utente, sulla sua infrastruttura (§1.10). Una FatturaPA importata nel "
              "pannello serve solo per archivio (https://www.fattura24.com/come-funziona/"
              "altri-documenti-e-contabilita/come-importare-i-dati-e-i-documenti/).",
        rate_limits=tuple(
            RateLimit(requests=requests, per=per, source="https://www.fattura24.com/api/introduzione/",
                      verified_on=_READ)
            for requests, per in ((30, "minute"), (200, "hour"), (500, "day"))),
        sandbox=_tested(
            "none", source="https://www.fattura24.com/documentazione-legale/regolamento-api/",
            notes="L'ambiente di test è a carico di chi integra (regolamento, §1.6): il "
                  "fornitore non ne ha uno.")),

    # ── I canali di SdI ────────────────────────────────────────────────
    "sdicoop": ProviderPreset(
        key="sdicoop", name="SdI via SdICoop (canale accreditato)", countries=("IT",),
        transport="sdicoop", kind="national_portal", renderer="fatturapa",
        credentials=("client_cert", "client_key"), supports=("send", "notify", "receive"),
        docs_url=_SDI_DOCS, docs_verified_on=_READ,
        endpoints_verified=False, setup_flags=("certificate",),
        guide_steps=("step.sdicoop_accreditation",), notifications="webhook",
        notes="Servizi web di SdI (SOAP con MTOM su TLS 1.2 a mutua autenticazione), "
              "aperti solo ai canali accreditati sul Sistema di Accreditamento. Client "
              "e gestori degli endpoint scritti e provati contro i WSDL/XSD ufficiali; "
              "gli indirizzi arrivano con l'accordo di servizio e vanno passati come "
              "base_url (SdIRiceviFile) ed extra['notifica_url'] (SdIRiceviNotifica). "
              "Un file per chiamata, al massimo 5 MB.",
        **_tested(
            "private", access="accreditation",
            source="https://www.fatturapa.gov.it/it/sistemainterscambio/sperimentazione/",
            notes="L'ambiente di test è quello dei test di interoperabilità e resta "
                  "disponibile dopo il passaggio in produzione («Gestire il canale»). "
                  "Trasmette e riceve «come se fosse in produzione ma privi di valore "
                  "legale»; i test verificano la comunicazione e «non riguardano il "
                  "contenuto dei file»; c'è un tetto giornaliero di invii. Gli indirizzi "
                  "e i codici destinatario di test stanno nel Sistema di Accreditamento.",
        ),
    ),
    "sdi_pec": ProviderPreset(
        key="sdi_pec", name="SdI via PEC (automatica)", countries=("IT",),
        transport="pec", kind="national_portal", renderer="fatturapa",
        credentials=("username", "password", "smtp_host", "imap_host"),
        supports=("send", "status", "receive"), notifications="mailbox",
        docs_url="https://www.fatturapa.gov.it/it/sistemainterscambio/", docs_verified_on=_READ,
        endpoints_verified=False,
        delivery_target="sdi01@pec.fatturapa.it",
        guide_steps=("step.pec_mailbox", "step.pec_assigned_address"),
        notes="Il canale ufficiale e gratuito, automatizzato: la FatturaPA parte "
              "dalla casella PEC del cliente (SMTP) e le ricevute di SdI si "
              "leggono dalla stessa casella (IMAP). Il primo invio va a "
              "sdi01@pec.fatturapa.it; l'indirizzo che SdI assegna con la prima "
              "risposta va salvato e usato da lì in avanti "
              "(PecMailboxRead.assigned_address). Molti hosting bloccano la posta "
              "in uscita: la connessione resta muta invece di essere rifiutata.",
        **_tested("none", source=_SDI_SPEC_SOURCE, notes=_PEC_NO_SANDBOX),
    ),

    # ── Canali senza API: il file lo consegna una persona ──────────────
    "agenzia_entrate": _manual(
        "agenzia_entrate", "Agenzia delle Entrate — Fatture e Corrispettivi", "IT",
        kind="national_portal", mode="portal",
        docs="https://ivaservizi.agenziaentrate.gov.it/", docs_verified_on=_READ, notifications="none",
        notes="Il canale ufficiale e gratuito. Il portale «Fatture e "
              "Corrispettivi» si usa a mano (accesso SPID/CIE/CNS) e non "
              "espone API a terzi; l'accesso applicativo esiste ma è SdICoop "
              "(web service SOAP su mTLS) o SFTP e richiede accreditamento "
              "presso l'Agenzia. Il canale SdICoop è nel trasporto 'sdicoop' "
              "(per chi è accreditato); il portale resta manuale: qui produciamo "
              "il file corretto, l'upload lo fai tu.",
        sandbox=_tested(
            "none", source="https://www.fatturapa.gov.it/it/sistemainterscambio/sperimentazione/",
            notes="Il portale non ha un ambiente di prova: ogni file caricato è una "
                  "trasmissione vera. L'ambiente di test di SdI esiste solo per i "
                  "canali accreditati SdICoop e SFTP (stesso ambiente dei test di "
                  "interoperabilità, file «privi di valore legale»).",
        )),
    "sdipec": _manual(
        "sdipec", "SdI via PEC", "IT", kind="national_portal", mode="pec",
        target="sdi01@pec.fatturapa.it", notifications="mailbox",
        docs="https://www.fatturapa.gov.it/it/sistemainterscambio/", docs_verified_on=_READ,
        notes="Il canale gratuito senza intermediari: si spedisce la FatturaPA "
              "come allegato dalla propria PEC. La PRIMA trasmissione va a "
              "sdi01@pec.fatturapa.it; SdI comunica col primo messaggio di "
              "risposta l'indirizzo da usare da lì in avanti. Messaggio con "
              "allegati entro 30 MB (specifiche tecniche SdI 1.8.4, §3.1.1, uguale "
              "nella 1.8.5 che vale dall'11/01/2027). Per l'invio e la lettura delle "
              "ricevute automatici: 'sdi_pec'.",
        sandbox=_tested("none", source=_SDI_SPEC_SOURCE, notes=_PEC_NO_SANDBOX)),
    "danea": _manual(
        "danea", "Danea Easyfatt", "IT", kind="accounting_platform", mode="app",
        docs="https://help.danea.it/easyfatt/Elenco_delle_fatture_elettroniche_inviate_e_ricevute.htm",
        docs_verified_on=_READ, notifications="none",
        notes="Programma desktop senza API. Una FatturaPA fatta con un altro software si "
              "trasmette dall'elenco delle fatture inviate, con TS Digital: pulsante "
              "Utilità, «Carica fattura di vendita da file».",
        sandbox=_tested("unknown", source="https://www.danea.it/software/easyfatt/xml/",
                        notes="Nessuna pagina parla di un ambiente di prova: ogni file "
                              "caricato è una trasmissione vera.")),
    "register_it": _manual(
        "register_it", "Register.it Fatturazione", "IT", kind="sdi_intermediary", mode="portal",
        target="https://efattura.register.it/", docs="https://www.register.it/fatturazione-elettronica/",
        docs_verified_on=_READ, notifications="none",
        notes="Nessuna API, per loro dichiarazione: «Non sono state previste integrazioni "
              "con software di terze parti e non è possibile accedere al servizio tramite "
              "API». La FatturaPA si carica nel portale, anche più d'una per volta, dal menu "
              "«Upload File Xml» (manuale: "
              "https://www.register.it/wp-content/uploads/manuale_utente.pdf).",
        sandbox=_tested("unknown", source="https://www.register.it/fatturazione-elettronica/",
                        notes="Nessuna pagina parla di un ambiente di prova: ogni file "
                              "caricato è una trasmissione vera.")),
    "assoinvoice": _manual(
        "assoinvoice", "AssoInvoice (AssoSoftware)", "IT", kind="accounting_platform", mode="app",
        docs="https://www.assosoftware.it/servizi-offerti/assoinvoice/", docs_verified_on=_READ,
        notifications="none",
        notes="Visualizzatore gratuito: apre e mostra una FatturaPA, non la trasmette. Serve "
              "a rileggere il file prima della consegna; a SdI ci si arriva da un altro "
              "canale (il portale dell'Agenzia, la PEC, un intermediario).",
        sandbox=_tested("unknown", source="https://www.assosoftware.it/servizi-offerti/assoinvoice/",
                        notes="Il programma non trasmette niente, quindi non c'è un invio da "
                              "provare.")),
}
