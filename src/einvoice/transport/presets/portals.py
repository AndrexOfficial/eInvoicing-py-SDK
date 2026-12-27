"""Portali nazionali e reti di un paese solo.

Ogni fatto viene dalla documentazione ufficiale dell'autorità o del gestore,
letta il giorno in :data:`_READ`; la pagina è accanto al fatto.
``endpoints_verified`` è vero solo dove indirizzo, accesso, invio e stato stanno
in un contratto pubblico e il preset li segue. Per e-Factura le richieste sono
ricostruite in ``tests/test_presets_portals.py``; KSeF e VERI*FACTU hanno un
adattatore loro, con le sue prove.
"""
from __future__ import annotations

from .model import AccessCheck, EvidenceCalls, InboxCalls, ProviderPreset, RateLimit, _hub, _sandbox

#: Il giorno in cui è stata letta la documentazione di ogni canale qui sotto.
_READ = "2026-12-26"

# ── le pagine citate più volte ─────────────────────────────────────────────
_CHORUS_DOCS = "https://portail.chorus-pro.gouv.fr/aife_documentation?id=kb_article_view&sysparm_article=KB0011554"
#: Le specifiche del 18/12/2026: stati, regole dei file, allegati «Services API» e «Vue détaillée».
_CHORUS_SPECS = "https://portail.chorus-pro.gouv.fr/aife_documentation?id=kb_article_view&sysparm_article=KB0011471"
_KSEF_DOCS = "https://github.com/CIRFMF/ksef-docs"
_ANAF_PAGES = "https://mfinante.gov.ro/static/10/eFactura"
_ANAF_API = f"{_ANAF_PAGES}/prezentare%20api%20efactura.pdf"
_SABIS_DOCS = "https://sabis.nbfc.lt/universali-sasaja/"
#: La specifica in vigore, v7.00 del 16/1/2026.
_SABIS_SPEC = "https://sabis.nbfc.lt/wp-content/uploads/2026/01/SABIS_TS_ISA-P17.00.docx"
_ERECHNUNG_DOCS = "https://www.erechnung.gv.at/erb/en_GB/tec_delivery_ws"
#: Il regolamento del 26/6/2026, con i WSDL, gli XSD e i manuali dei servizi web.
_ISDS_RULES = "https://datovka.gov.cz/info/files/2256_Provozni_rad_ISDS_26_06_2026.zip"
_FACE_API = ("https://administracionelectronica.gob.es/ctt/resources/Soluciones/334/Descargas/"
             "FACe%20-%20Manual%20de%20API%20de%20Proveedores.pdf?idIniciativa=334&idElemento=28754")
_FACE_SOAP = ("https://administracionelectronica.gob.es/ctt/resources/Soluciones/334/Descargas/"
              "Manual%20SOAP%20Retrocompatible%20facturasspp.pdf?idIniciativa=334&idElemento=27016")
_DIGIPOORT_MOVE = "https://aansluiten.procesinfrastructuur.nl/site/nieuwe-digipoort/digipoort-migratie"
_NEMHANDEL_DEMO = "https://nemhandel.dk/vejledning-vejleding-til-nemhandel-demo-miljoe-test-miljoe"
_CONEXTRADE = ("https://www.swisscom.ch/en/business/enterprise/offer/platforms-applications/"
               "business-process-tranformation/conextrade.html")

#: KSeF: i limiti delle chiamate che servono a ogni fattura, emessa o ricevuta.
#: In prova sono dieci volte più alti, nell'ambiente DEMO uguali.
_KSEF_RATES = tuple(
    RateLimit(requests=requests, per=per, scope=f"{call}, per contesto e indirizzo IP",
              source=f"{_KSEF_DOCS}/blob/main/limity/limity-api.md", verified_on=_READ)
    for call, requests, per in (
        ("apertura di una sessione", 30, "minute"), ("apertura di una sessione", 120, "hour"),
        ("invio di una fattura", 30, "minute"), ("invio di una fattura", 180, "hour"),
        ("elenco delle fatture ricevute", 16, "minute"), ("elenco delle fatture ricevute", 20, "hour"),
        ("scarico di una fattura", 16, "minute"), ("scarico di una fattura", 64, "hour"),
        ("ordine di un pacchetto di fatture", 16, "minute"), ("ordine di un pacchetto di fatture", 20, "hour"),
        ("stato di un pacchetto", 60, "minute"), ("stato di un pacchetto", 600, "hour")))

#: e-Factura: i limiti di ogni servizio. Per i file delle fatture ce n'è uno solo, quello di tutti.
_ANAF_RATES = tuple(
    RateLimit(requests=requests, per=per, scope=scope, source=f"{_ANAF_PAGES}/limiteApeluriAPI.txt",
              verified_on=_READ)
    for scope, requests, per in (
        ("tutte le chiamate", 1000, "minute"), ("solo lo stato, per messaggio", 100, "day"),
        ("solo l'elenco semplice, per CIF", 1500, "day"), ("solo l'elenco a pagine, per CIF", 100_000, "day"),
        ("solo lo scarico, per messaggio", 10, "day"),
        ("solo le risposte ai fornitori (RASP), per CIF", 1000, "day")))

#: SABIS: gli elenchi si chiedono di rado, con qualunque parametro. Il resto non ha un limite scritto.
_SABIS_RATES = tuple(
    RateLimit(requests=1, per="minute", every=every, scope=scope, source=_SABIS_SPEC, verified_on=_READ)
    for scope, every in (("solo l'elenco delle fatture, per integrazione", 10),
                         ("solo l'elenco degli stati, per integrazione", 5)))

#: Chorus Pro: gli stati di una fattura (specifiche «Socle» V5.2, cap. 3) e, con ``IN_``, quelli di un
#: flusso (``consulterCRDetaille``). Una validazione fuori termine vale come fatta.
_CHORUS_STATES = {
    "DEPOSEE": "submitted", "IN_INTEGRE": "submitted",
    **dict.fromkeys((
        "EN_COURS_ACHEMINEMENT", "A_VALIDER_1", "VALIDEE_1", "ABSENCE_VALIDATION_1_HORS_DELAI", "A_VALIDER_2",
        "VALIDEE_2", "ABSENCE_VALIDATION_2_HORS_DELAI", "IN_RECU", "IN_TRAITE_SE_CPP", "IN_EN_ATTENTE_TRAITEMENT_CPP",
        "IN_EN_COURS_TRAITEMENT_CPP", "IN_EN_ATTENTE_RETRAITEMENT_CPP"), "pending"),
    **dict.fromkeys((
        "MISE_A_DISPOSITION", "PRISE_EN_COMPTE_DESTINATAIRE", "TRANSMISE_MOA", "SUSPENDUE", "COMPLETEE"), "delivered"),
    **dict.fromkeys((
        "SERVICE_FAIT", "MANDATEE", "MISE_A_DISPOSITION_COMPTABLE", "COMPTABILISEE", "MISE_EN_PAIEMENT"), "accepted"),
    "A_RECYCLER": "not_delivered",
    # Un flusso integrato in parte ha lasciato fuori la fattura che la ricerca non trova.
    **dict.fromkeys(("REJETEE", "REFUSEE_1", "REFUSEE_2", "IN_REJETE", "IN_INTEGRE_PARTIEL"), "rejected"),
    "IN_INCIDENTE": "error"}

PRESETS: dict[str, ProviderPreset] = {
    "chorus_pro": _hub(
        "chorus_pro", "Chorus Pro", ("FR",), kind="national_portal", renderer="cii",
        base_url="https://api.piste.gouv.fr", auth_url="https://oauth.piste.gouv.fr",
        creds=("client_id", "client_secret", "username", "password"),
        docs=_CHORUS_DOCS, docs_verified_on=_READ, supports=("send", "status", "receive"),
        extra={
            "auth_scheme": "oauth2", "token_path": "/api/oauth/token", "token_fields": {"scope": "openid"},
            "headers": {"cpro-account": "{basic}"},
            # Gli host sono in KB0011554. Percorsi e campi vengono dallo swagger «AIFE - Chorus Pro -
            # Factures» 1.0.0 (basePath /cpro/factures), che AIFE elenca su
            # https://www.data.gouv.fr/dataservices/api-chorus-pro; l'allegato API V6.2 dà gli stessi.
            "upload_path": "/cpro/factures/v1/deposer/flux",
            "content_field": "fichierFlux", "filename_field": "nomFichier", "company_field": "",
            "extra_fields": {"syntaxeFlux": "IN_DP_E1_CII_16B", "avecSignature": False},
            "id_field": "numeroFluxDepot", "status_map": _CHORUS_STATES},
        endpoints_verified=True, document_states_url=_CHORUS_SPECS, notifications="polling",
        notes="Portale delle fatture al settore pubblico francese (AIFE): prende CII, UBL e Factur-X, fino a 10 MB. "
              "Dal 1/9/2026 le imprese grandi e intermedie ci arrivano con una piattaforma accreditata; le altre "
              "possono usare queste API fino al 31/8/2027. Servono due accessi: un'applicazione su PISTE (client_id, "
              "client_secret) e l'account tecnico di Chorus Pro (username, password), che viaggia nell'intestazione "
              "cpro-account. L'ente si trova dal SIRET, 14 cifre in registration_number; molti vogliono anche il "
              "codice del servizio, in buyer_reference. Il numero della fattura ha al massimo 20 caratteri. Una "
              "fattura scartata nei controlli non compare fra quelle inviate: il motivo si legge sul portale, o qui "
              "con extra['report_path'], il percorso di consulterCRDetaille (API «Transverses»), che AIFE pubblica "
              "solo su PISTE dopo l'accesso. Chi riceve scarica un pivot con la fattura e gli allegati "
              "(attachments()); le fatture dei lavori pubblici non sono nell'elenco.",
        setup_flags=("oauth2",),
        sandbox=_sandbox(
            "public", url="https://sandbox-api.piste.gouv.fr", auth_url="https://sandbox-oauth.piste.gouv.fr",
            access="signup", signup_url="https://chorus-pro.gouv.fr/qualif", source=_CHORUS_DOCS, verified_on=_READ,
            notes="È la «qualification»: un portale a parte, gratuito, con aziende ed enti fittizi (i «matelas de "
                  "données»); non si possono creare aziende proprie. L'applicazione di prova si crea su "
                  "https://piste.gouv.fr/ e non vale in produzione.")),
    # Indirizzi dal campo `servers` dell'OpenAPI di ciascun ambiente
    # (api{,-demo,-test}.ksef.mf.gov.pl/docs/v2/openapi.json, 08/12/2026) e da
    # srodowiska.md, riletto il 26/12/2026.
    "ksef": ProviderPreset(
        key="ksef", name="KSeF (Krajowy System e-Faktur)", countries=("PL",),
        transport="ksef", kind="national_portal", renderer="ksef",
        credentials=("api_key", "company_id"), supports=("send", "status", "receive"),
        base_url="https://api.ksef.mf.gov.pl/v2", docs_url=_KSEF_DOCS, docs_verified_on=_READ,
        endpoints_verified=True, notifications="polling", rate_limits=_KSEF_RATES,
        notes="Sistema del Ministero delle Finanze polacco. Accetta solo il formato nazionale FA(3), che questo "
              "pacchetto scrive (renderer 'ksef'). Si entra con un token KSeF; ambienti test, demo e produzione "
              "(extra['environment']). Il regolamento in vigore ammette quel token fino al 31/12/2026 (Dz.U. 2025 "
              "poz. 1815, §13) e il Ministero annuncia token nuovi in produzione dal 1/1/2027: prima di gennaio "
              "controllare quale vale. Le fatture ricevute si elencano per data di archiviazione e si scaricano una "
              "per una: il KSeF ammette 20 elenchi e 64 file all'ora per azienda e indirizzo, e chiede di non "
              "rileggere l'elenco più di una volta ogni 15 minuti. Chi ne riceve di più usa i pacchetti, che il "
              "Ministero consiglia: export_received, o extra['use_exports']=True, ne porta fino a 10.000 per volta "
              "coi file.",
        guide_steps=("step.ksef_token", "step.copy_company_id", "step.ksef_test_environment"),
        **_sandbox(
            "public", url="https://api-test.ksef.mf.gov.pl/v2", access="open",
            source=f"{_KSEF_DOCS}/blob/main/srodowiska.md", verified_on=_READ,
            notes="Ambiente TEST aperto a tutti: accetta certificati autofirmati, i dati non sono isolati fra "
                  "integratori (usare NIP casuali, mai dati veri). Manutenzione possibile dalle 16 alle 18. C'è "
                  "anche l'ambiente DEMO di preproduzione, https://api-demo.ksef.mf.gov.pl/v2 "
                  "(extra['environment']='demo').")),
    "efactura_anaf": _hub(
        "efactura_anaf", "e-Factura (ANAF)", ("RO",), kind="national_portal",
        base_url="https://api.anaf.ro/prod/FCTEL/rest", creds=("api_key", "company_id"),
        docs="https://mfinante.gov.ro/ro/web/efactura/informatii-tehnice", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        extra={
            "auth_scheme": "bearer", "body_format": "xml", "answer_format": "xml",
            "upload_path": "/upload?standard={document_type}&cif={company_id}",
            "document_types": {"invoice": "UBL", "credit_note": "CN"},
            "id_field": "index_incarcare", "error_field": "Errors",
            "status_path": "/stareMesaj?id_incarcare={id}", "status_field": "stare",
            "message_field": "Errors.errorMessage",
            "status_map": {
                "in prelucrare": "pending",
                # «ok»: validata, e da quel momento disponibile al cliente.
                "ok": "delivered",
                "nok": "rejected", "XML cu erori nepreluat de sistem": "rejected"}},
        endpoints_verified=True, notifications="polling", document_states_url=_ANAF_API,
        rate_limits=_ANAF_RATES,
        access_check=AccessCheck(path="/listaMesajeFactura?zile=1&cif={company_id}&filtru=P",
                                 source=f"{_ANAF_PAGES}/listamesaje.html", verified_on=_READ),
        # L'elenco semplice, per chi ha un percorso d'invio suo; l'adattatore usa quello a pagine.
        inbox=InboxCalls(
            path="/listaMesajeFactura?zile={days}&cif={company_id}&filtru=P", items="mesaje",
            only={"tip": "FACTURA PRIMITA"}, empty_when={"eroare": "Nu exista mesaje"}, page_size=500,
            at_field="data_creare", at_format="%Y%m%d%H%M", utc_offset=2, sender_field="cif_emitent",
            default_days=30, max_days=60, file_path="/descarcare?id={id}", zipped=True,
            source=f"{_ANAF_PAGES}/listamesaje.html", verified_on=_READ),
        evidence=EvidenceCalls(path="/descarcare?id={id}", kind="original", via="id_descarcare", zipped=True,
                               source=f"{_ANAF_PAGES}/descarcare.html", verified_on=_READ),
        notes="Sistema nazionale romeno. Vuole la CIUS-RO: renderizzare con renderer_for_country('RO'). api_key è il "
              "token OAuth 2.0 di ANAF, che si ottiene nel browser con un certificato digitale qualificato "
              "(https://logincert.anaf.ro/anaf-oauth2/v1/authorize): dura 90 giorni, il refresh token 365. "
              "company_id è il CIF. La fattura decide il servizio: a chi non è in Romania parte con &extern=DA, a un "
              "consumatore senza codice (tredici zeri al posto del CNP) va su /uploadb2c. Per un consumatore col suo "
              "codice serve extra['b2c']=True; extra['extern'] cambia la scelta per l'estero, extra['autofactura'] "
              "dice che la fattura la scrive chi compra. L'elenco va indietro di 60 giorni. L'originale è lo ZIP con "
              "la firma del Ministero: fetch_received per una fattura ricevuta, fetch_evidence per una inviata (di "
              "una scartata porta i motivi). A chi l'ha emessa si risponde con un testo libero: "
              "send_response(…, note=…).",
        setup_flags=("oauth2", "certificate"),
        sandbox=_sandbox(
            "public", url="https://api.anaf.ro/test/FCTEL/rest", access="signup",
            signup_url="https://www.anaf.ro/InregOauth", source=_ANAF_API, verified_on=_READ,
            notes="Stessi servizi della produzione, con test al posto di prod nel percorso. Chi sviluppa registra "
                  "l'applicazione da sé; il token si chiede allo stesso indirizzo, col certificato di chi ha i "
                  "diritti SPV sull'azienda. Per provare il solo token c'è "
                  "https://api.anaf.ro/TestOauth/jaxrs/hello?name=prova.")),
    "sabis": _hub(
        "sabis", "SABIS", ("LT",), kind="national_portal", base_url="https://api.sabis.nbfc.lt/api",
        creds=("username", "password"), docs=_SABIS_DOCS, docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        extra={
            "auth_scheme": "oauth2", "token_path": "/auth", "token_auth": "basic", "token_format": "json",
            # postInvoice e getInvoiceByUID (specifica v7.00, §2.2.2.5 e §2.2.2.1).
            "upload_path": "/invoices", "content_field": "eInvoice", "content_encoding": "text",
            "filename_field": "", "company_field": "", "id_field": "invoiceUID",
            "status_path": "/invoices/{id}", "status_items": "dataStates", "status_latest_by": "date",
            "status_field": "state", "message_field": "note",
            "status_map": {
                **dict.fromkeys(("PROVIDED", "CHECKED", "RETURNED_TO_BUYER"), "delivered"),
                **dict.fromkeys(("APPROVED", "ACCEPTED", "PAYDED"), "accepted"),
                # Una fattura restituita aspetta una versione corretta: così com'è non vale.
                **dict.fromkeys(("REJECTED", "RETURNED_TO_SUPPLIER"), "rejected")}},
        endpoints_verified=True, document_states_url=_SABIS_SPEC, notifications="polling", rate_limits=_SABIS_RATES,
        notes="Sistema lituano delle fatture al settore pubblico (NBFC), obbligatorio per chi fattura a un ente. "
              "username e password sono l'ID e il codice di accesso dell'integrazione: li crea l'amministratore "
              "dell'organizzazione nel portale (Organizacija, Integracijos, Pridėti sistemą), e il codice si vede "
              "una volta sola. Prende Peppol BIS Billing 3.0 in euro, fino a 300 righe, con la scadenza. Le due "
              "aziende si riconoscono dal codice, in registration_number; un ente senza partita IVA vuole anche "
              "l'indirizzo elettronico (endpoint_scheme '0200', col codice in endpoint_id). Il contratto va in un "
              "DocumentReference di tipo contract, col numero registrato in SABIS, o ŽODINĖ se è a voce. Un ente può "
              "restituire una fattura da correggere: send_corrected la rimanda, e resta la stessa. Per controllare "
              "molte fatture SABIS vuole l'elenco degli stati (fetch_statuses), una volta ogni 5 minuti; quello "
              "delle fatture, che serve anche a recover, una ogni 10. Chi fattura dall'estero passa da Peppol.",
        sandbox=_sandbox(
            "public", url="https://api.sabis-mok.nbfc.lt/api", access="signup",
            signup_url="https://sabis-mok.nbfc.lt", source=_SABIS_DOCS, verified_on=_READ,
            notes="È l'ambiente di formazione (mokomoji aplinka): stesse chiamate, con le organizzazioni e gli "
                  "utenti copiati dal sistema di prima. L'integrazione, col suo ID e il suo codice, si crea anche "
                  "lì.")),
    "erechnung_at": _hub(
        "erechnung_at", "e-Rechnung.gv.at", ("AT",), kind="national_portal",
        base_url="https://txm.portal.at/at.gv.bmf.erb/V2", creds=("username", "password"), docs=_ERECHNUNG_DOCS,
        supports=("send",), docs_verified_on=_READ, endpoints_verified=True, notifications="webhook",
        notes="Il portale delle fatture allo Stato austriaco, obbligatorio per i suoi fornitori dal 2014, e agli altri "
              "enti che vi aderiscono. username e password sono quelli di un «Webservice-Konto», che l'azienda apre "
              "nel portale USP col permesso «e-Rechnung.gv.at Webservice»; chi fattura dall'estero passa da Peppol. "
              "Prende la UBL. Il riferimento dell'ordine, che dà l'ente e decide chi riceve, va in un "
              "DocumentReference di tipo order; il numero di fornitore (Lieferantennummer) nel tax_code del venditore. "
              "Con un numero d'ordine di dieci cifre ogni riga deve dire la sua posizione nell'ordine, che questo "
              "pacchetto non scrive: serve il codice di chi compra (Z01, o Z01:riferimento). Il portale vuole anche "
              "l'email del venditore e la data o il periodo della prestazione, che questo pacchetto scrive nelle righe "
              "(period_start, period_end). L'esito del controllo sul contenuto arriva una volta sola: per email al "
              "venditore, o a extra['email'], oppure con una chiamata a extra['callback_url'], su una porta fra 8080, "
              "8412, 44300-44399 e 58700-58799. Quella chiamata non è firmata: l'indirizzo deve avere una parte "
              "segreta. check_document fa controllare una fattura senza presentarla.",
        sandbox=_sandbox(
            "public", url="https://txm.portal.at/at.gv.bmf.erb.test/V2", access="request", verified_on=_READ,
            source="https://www.erechnung.gv.at/erb/en_GB/tec_test_ws",
            notes="Lo stesso utente, col permesso «e-Rechnung.gv.at Webservice (T)»: se in USP non compare lo attiva "
                  "support-erb@brz.gv.at. Perché una fattura sia accettata serve un ordine di prova: lo crea un "
                  "servizio a parte, createTestOrder, con una chiave chiesta allo stesso indirizzo.")),
    "isds": _hub(
        "isds", "ISDS (datové schránky)", ("CZ",), kind="national_portal", base_url="https://ws1.datovka.gov.cz",
        creds=("username", "password"), docs="https://datovka.gov.cz/info/cs/80.html", docs_verified_on=_READ,
        supports=("send", "status"),
        extra={"status_map": {
            **dict.fromkeys(("1", "2"), "submitted"), **dict.fromkeys(("4", "5", "6", "7"), "delivered"),
            # 3: l'ha fermato l'antivirus. 8: la casella di chi riceve è stata chiusa.
            **dict.fromkeys(("3", "8"), "not_delivered")}},
        endpoints_verified=True, document_states_url=_ISDS_RULES, notifications="polling",
        notes="Le caselle dati, dove la pubblica amministrazione ceca riceve anche le fatture, in UBL o CII. username "
              "e password sono di un utente della casella di chi manda, col diritto di creare messaggi, cercare le "
              "caselle e vedere le ricevute; i servizi web si usano senza registrarsi. Se l'utente ha scelto una "
              "password che scade, dopo la scadenza si cambia solo nel portale. La casella di chi compra si trova "
              "dal suo IČO, in registration_number; extra['boxes'], da IČO a casella, la dice senza cercarla. Verso "
              "un ente pubblico il messaggio è gratuito; fra privati si paga, e parte solo con "
              "extra['paid_messages']=True. Lo stato dice se il messaggio è nella casella e se qualcuno ci è entrato, "
              "e per controllarne molti ISDS vuole fetch_statuses. Il messaggio si scarica per 90 giorni da quando "
              "chi lo riceve è entrato nella casella; la ricevuta firmata anche dopo. Qui non si riceve: nella "
              "stessa casella arrivano gli atti del fisco e dei tribunali, e leggere l'elenco vale come notifica.",
        sandbox=_sandbox(
            "public", url="https://ws1.datovka-test.gov.cz", access="request", verified_on=_READ,
            source="https://datovka.gov.cz/info/cs/95.html",
            notes="Le caselle di prova si chiedono dal portale di quella vera: Nastavení, Pro vývojáře, Testovací "
                  "schránky. Ne servono due: alla propria non si scrive.")),
    # Spagna, settore pubblico. Il pacchetto scrive e firma il file; lo consegna
    # una persona sul portale dei fornitori. Chi ha un certificato d'integratore
    # lo manda dal programma: è la scheda dopo, face_webservice.
    "face": ProviderPreset(
        key="face", name="FACe", countries=("ES",), transport="file",
        kind="national_portal", renderer="facturae", credentials=(),
        supports=("send",), docs_url="https://administracionelectronica.gob.es/ctt/face/descargas",
        docs_verified_on=_READ, endpoints_verified=True,
        notes="Punto General de Entrada de Facturas Electrónicas della PA spagnola. "
              "Il file Facturae 3.2.2 lo scrive il renderer 'facturae' (codici DIR3 "
              "con FacturaeDetails.for_face), la firma XAdES-EPES "
              "einvoice.xades.sign_facturae con un certificato qualificato; si carica "
              "su https://proveedores.face.gob.es/inicio. Chi ha un certificato iscritto al portale degli "
              "integratori la manda dal programma, con il fornitore 'face_webservice'. Un "
              "file per fattura (FACe rifiuta i lotti, codici 419/420). FACe ammette anche UBL e CII EN 16931 "
              "con una sua CIUS, che questo pacchetto non scrive.",
        guide_steps=("step.face_dir3", "step.face_signature", "step.face_upload"),
        **_sandbox(
            "public", url="https://se-integradores-face.redsara.es/inicio", access="signup",
            source=_FACE_API, verified_on=_READ,
            notes="Ambiente Servicios Estables (SE), per chi integra le API: ci si registra da soli, con un "
                  "certificato o Cl@ve. Le API di prova stanno su https://se-api-face.redsara.es/providers/doc, "
                  "quelle vere su https://api.face.gob.es/providers/doc. Del portale dei fornitori non è "
                  "pubblicato un indirizzo di prova: le fatture caricate lì sono reali.")),
    "face_webservice": _hub(
        "face_webservice", "FACe (servizio web per integratori)", ("ES",), kind="national_portal",
        renderer="facturae", base_url="https://webservice.face.gob.es/facturasspp2", creds=("password",),
        docs=_FACE_SOAP, docs_verified_on=_READ,
        extra={"status_map": {
            "1200": "submitted", "1300": "delivered", "2400": "accepted", "2500": "accepted", "2600": "rejected",
            "3100": "rejected"}},
        endpoints_verified=True, notifications="polling", document_states_url=_FACE_SOAP,
        notes="Lo stesso portale della scheda 'face', per chi manda dal proprio programma. Il certificato si iscrive "
              "su https://integradores.face.gob.es/inicio: dichiarazione di conformità, una piattaforma col servizio "
              "di invio delle fatture, la parte pubblica del certificato; l'opzione «servicio a terceros» serve a chi "
              "manda per altre aziende. Qui il PKCS#12 va in extra['p12'] o extra['p12_path'], la sua password in "
              "password. Un file già firmato parte com'è; una Facturae non firmata si firma con lo stesso certificato "
              "se extra['signer_role'] dice a che titolo: 'emisor' per le proprie fatture, 'tercero' per quelle di "
              "altri. FACe scrive i cambi di stato all'email del venditore, o a extra['email']. "
              "request_cancellation chiede all'ente di annullare una fattura. Lo stato si legge solo delle fatture "
              "mandate così: quelle caricate sul portale si seguono dal portale (codice 316), dove stanno anche le "
              "ricevute in PDF. Una richiesta arriva a 8 MB.",
        setup_flags=("certificate",),
        sandbox=_sandbox(
            "public", url="https://se-face-webservice.redsara.es/facturasspp2", access="signup",
            signup_url="https://se-integradores-face.redsara.es/inicio", source=_FACE_SOAP, verified_on=_READ,
            notes="Ambiente Servicios Estables (SE): lo stesso servizio, coi certificati iscritti sul suo portale "
                  "degli integratori, dove si entra da soli con un certificato o Cl@ve.")),
    # Spagna, VERI*FACTU: i registri di fatturazione all'AEAT, non la fattura.
    "verifactu": ProviderPreset(
        key="verifactu", name="VERI*FACTU (AEAT)", countries=("ES",),
        transport="verifactu", kind="national_portal", renderer="verifactu",
        credentials=("password",), supports=("send",),
        base_url="https://www1.agenciatributaria.gob.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
        docs_url="https://www.agenciatributaria.es/AEAT.desarrolladores/Desarrolladores/_menu_/"
                 "Documentacion/Sistemas_Informaticos_de_Facturacion_y_Sistemas_VERI_FACTU/"
                 "Sistemas_Informaticos_de_Facturacion_y_Sistemas_VERI_FACTU.html",
        docs_verified_on=_READ, endpoints_verified=True, setup_flags=("certificate",), notifications="answer",
        notes="Servizio web SOAP dell'AEAT per i registri di fatturazione (RD "
              "1007/2023, Orden HAC/1177/2024). Indirizzi dal WSDL ufficiale "
              "(tikeV1.0); messaggio validato in prova contro gli XSD ufficiali, non "
              "provato contro il servizio vivo. La credenziale è il certificato "
              "qualificato: il PKCS#12 in extra['p12'] o extra['p12_path'], la sua "
              "password in 'password'; extra['seal']=True per un certificato di sigillo. "
              "Solo modalità VERI*FACTU; adeguamento obbligatorio prima del 6/10/2028 "
              "(RDL 43/2026).",
        guide_steps=("step.verifactu_certificate", "step.verifactu_software",
                     "step.verifactu_chain"),
        **_sandbox(
            "public", signup_url="https://preportal.aeat.es/", access="open",
            url="https://prewww1.aeat.es/wlpl/TIKE-CONT/ws/SistemaFacturacion/VerifactuSOAP",
            source="https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/"
                   "aplicaciones/es/aeat/tikeV1.0/cont/ws/SistemaFacturacion.wsdl", verified_on=_READ,
            notes="Entorno de pruebas externas dell'AEAT (porta SistemaVerifactuPruebas "
                  "del WSDL): stesso messaggio, connessione TLS con il certificato "
                  "client come in produzione. Il certificato è l'unica condizione: niente "
                  "registrazione, niente effetti fiscali. L'AEAT chiede di non farci prove di "
                  "carico. Il QR di prova punta a prewww2.aeat.es.")),
    "digipoort": _hub(
        "digipoort", "Digipoort", ("NL",), kind="national_portal", creds=(),
        docs="https://www.logius.nl/onze-dienstverlening/gegevensuitwisseling/digipoort", docs_verified_on=_READ,
        supports=("send", "status"), notifications="polling",
        missing_adapter="Digipoort prende la UBL-OHNL 1.9, che questo pacchetto non scrive, in messaggi SOAP (WUS) "
                        "firmati con un certificato PKIoverheid",
        notes="Canale di Logius per le fatture alla PA olandese. Il collegamento è gratuito, il certificato "
              "PKIoverheid si compra. Lo Stato preferisce Peppol, e Logius consiglia questo canale solo sopra una "
              "cinquantina di fatture a settimana: di solito conviene un access point, con la NLCIUS di "
              "renderer_for_country('NL', b2g=True). Digipoort prende un altro formato, la UBL-OHNL 1.9 "
              "(https://www.logius.nl/onze-dienstverlening/gegevensuitwisseling/ubl-ohnl). Dal 1/12/2026 c'è solo "
              "il nuovo Digipoort: i suoi indirizzi per le fatture si leggono dopo l'accesso al sito.",
        setup_flags=("certificate",),
        sandbox=_sandbox(
            "private", source=_DIGIPOORT_MOVE, verified_on=_READ, access="request",
            signup_url="https://aansluiten.procesinfrastructuur.nl/site/registratienieuw",
            notes="È l'ambiente di preproduzione: vuole un certificato PKIoverheid, i certificati di prova non sono "
                  "ammessi. Prima c'è la Aansluit Suite, che simula il dialogo con Digipoort "
                  "(https://aansluiten.procesinfrastructuur.nl/site/aansluitstappen/testen). Gli indirizzi si "
                  "leggono dopo la registrazione.")),
    "nemhandel": _hub(
        "nemhandel", "Nemhandel", ("DK",), kind="national_portal", creds=(),
        docs="https://nemhandel.dk/vejledning-en-teknisk-introduktion-til-nemhandel", docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        missing_adapter="Nemhandel è una rete AS4 fra access point, con busta SBDH e certificato danese, e la "
                        "fattura è OIOUBL 2.1, che questo pacchetto non scrive",
        notes="Rete nazionale danese (Erhvervsstyrelsen), solo per scambi fra soggetti danesi: ci si entra con un "
              "CVR e un certificato MitID Erhverv, o passando da un access point che ne ha uno. Aprirne uno proprio "
              "non chiede un'autorizzazione. Per chi non ne ha lo Stato offre solo un modulo web da compilare a "
              "mano. Gli enti pubblici ricevono anche Peppol, che è la via dall'estero. Dal 1/3/2027 i programmi di "
              "contabilità registrati iscrivono da soli i loro clienti "
              "(https://nemhandel.dk/e-fakturering-bliver-den-nye-faelles-maade-fakturere). Il passaggio dalla "
              "OIOUBL a Peppol è deciso, senza una data "
              "(https://nemhandel.dk/afsluttet-hoering-om-overgangen-til-peppol-en-faelles-e-faktura).",
        setup_flags=("certificate",),
        sandbox=_sandbox(
            "public", url="https://edel-demo.nemhandel.dk/as4", source=_NEMHANDEL_DEMO, verified_on=_READ,
            notes="È il punto di arrivo dimostrativo: ci si invia dal proprio access point, con un certificato MitID "
                  "di prova. Il destinatario GLN 5798009811639 accetta ogni documento e poi lo cancella. Nel "
                  "registro di prova si possono iscrivere punti di arrivo propri.")),
    "ebill_ch": _hub(
        "ebill_ch", "eBill (SIX)", ("CH",), kind="access_point", creds=(),
        base_url="https://api.six-group.com/api/pns/networkpartner/v6",
        docs="https://www.ebill.ch/en/home/download-center.html", docs_verified_on=_READ,
        supports=("send", "status"), national_format="eBill PDF/A-3 (SIX)", notifications="polling",
        notes="Circuito svizzero delle fatture nell'e-banking, gestito da SIX. Le API sono dei soli network partner, "
              "con contratto e certificato: chi fattura sceglie uno di loro "
              "(https://www.ebill.ch/en/home/business/network-partners-at-a-glance.html) e integra le sue. Il "
              "documento è un PDF/A-3b firmato con dentro l'XML di SIX. La versione 7 delle API è prevista per "
              "giugno 2027, e la 6 non ha una fine fissata. Non è un obbligo di legge. Le fatture "
              "all'amministrazione federale passano da PostFinance o Conextrade, o in PDF per email "
              "(https://www.efv.admin.ch/de/e-rechnungen-zustellen).",
        setup_flags=("contract", "certificate"),
        sandbox=_sandbox(
            "public", url="https://api-preprod.np.six-group.com/api/pns/xp/networkpartner/v6", access="request",
            source="https://www.ebill.ch/en/home/download-center.html", verified_on=_READ,
            signup_url="https://www.ebill.ch/en/home/partner/partner-contact.html",
            notes="Ambiente XP, solo per i network partner; ce n'è un secondo, XE. Niente dati riservati, al massimo "
                  "500 fatture al giorno, niente prove di carico, manutenzione il giovedì. Prima della "
                  "produzione SIX fa un collaudo.")),
    "swisscom_conextrade": _hub(
        "swisscom_conextrade", "Conextrade (Swisscom)", ("CH",), docs=_CONEXTRADE, docs_verified_on=_READ,
        supports=("send", "status", "receive"),
        notes="Hub di Swisscom per ordini e fatture, e network partner di eBill. È una delle due vie "
              "dell'amministrazione federale per le fatture in dati (l'altra è PostFinance), dove la fattura "
              "elettronica è obbligatoria per contratti sopra CHF 5'000. Swisscom non è nell'elenco dei fornitori "
              "certificati Peppol. Nessuna documentazione pubblica delle API: indirizzo, formato e credenziali si "
              "chiedono a customercare.conextrade@swisscom.com.",
        sandbox=_sandbox(
            "unknown", source=_CONEXTRADE, verified_on=_READ,
            notes="Letti il sito di Swisscom e la scheda su ebill.ch: niente su un ambiente di prova. Chiedere a "
                  "customercare.conextrade@swisscom.com (+41 848 860 200) se c'è e come si apre.")),
}
