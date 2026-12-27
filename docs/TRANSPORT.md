# Trasporti

Un trasporto porta su un canale un documento già scritto e dice com'è andata, con le stesse parole
per ogni canale.

```python
from einvoice import get_renderer, transport_for_provider

transport = transport_for_provider("aruba", environment="sandbox", username="…", password="…")
rendered = get_renderer("fatturapa", transmitter=transport.transmitter).render(invoice)

result = await transport.transmit(rendered, invoice)          # SubmissionResult
status = await transport.fetch_status(result.provider_id)     # TransportStatus
```

`transport_for_provider` parte dalla scheda di un fornitore ([PROVIDERS.md](PROVIDERS.md)) e ne prende
indirizzi, nomi dei campi e ambiente di prova. Le credenziali si passano per nome, le opzioni
dell'adattatore dentro `extra` (`auth_url`, `sender_id`, `receiver_scheme`…). Un nome che nessuno legge è un
errore con `environment=`, un avviso senza.

Lo stesso adattatore si costruisce da una configurazione scritta a mano, con le stesse regole:

```python
from einvoice.transport import TransportConfig, available_transports, get_transport

available_transports()     # ['aruba', 'fattureincloud', 'fattureincloud_xml', 'file', 'hub', 'ksef', 'pec', …]
transport = get_transport("aruba", TransportConfig(name="aruba", username="…", password="…",
                                                   environment="sandbox"))
```

L'ambiente si sceglie per nome: `"production"`, `"sandbox"`, `"simulator"`, oppure `"test"`, che prova qualunque
fornitore, nel suo ambiente se quello che si passa basta e altrimenti nel simulatore (`transport.trial` dice quale). Il solo
`sandbox=True` della 0.12 vale ancora e fa ciò che faceva: porta a un ambiente di prova **solo** dove il fornitore ne
pubblica uno (`preset.sandbox_switches_host`), e altrove gli invii sono veri. Le due forme sono in
[ENVIRONMENTS.md](ENVIRONMENTS.md).

`EInvoiceEngine` fa il giro intero: controlla, scrive, firma, manda, archivia e segue gli esiti
([INTEGRATION.md](INTEGRATION.md)).

| Metodo | Che cosa fa |
|---|---|
| `await transmit(rendered, invoice)` | manda il documento, una volta sola |
| `await fetch_status(provider_id)` | legge a che punto è |
| `await recover(rendered, invoice, raw=…)` | dopo un esito sconosciuto dice se il documento era arrivato. Non manda niente |
| `await resend(rendered, invoice, raw=…)` | riprende un invio quando una persona lo chiede: cerca come `recover`, e manda il documento se non c'è o se non si può sapere |
| `await check()` | dice che cosa farebbe un invio, senza mandare niente |
| `parse_notification(payload)` | legge una notifica del fornitore. `None` = non è un esito |
| `received()`, `list_received()`, `fetch_received(id)` | le fatture dei fornitori ([RECEIVING.md](RECEIVING.md)) |
| `await fetch_evidence(id)` | le ricevute e gli originali da conservare ([RECEIVING.md](RECEIVING.md#le-prove-di-un-invio)) |
| `await send_response(id, "accepted")` | risponde a chi ha emesso una fattura ([RECEIVING.md](RECEIVING.md#rispondere-a-una-fattura)) |

Un trasporto sa fare ciò che c'è in `transport.operations` (`send`, `status`, `notify`, `recover`, `access`, `receive`,
`confirm`, `evidence`, `respond`). Il resto è `NotSupported`, che è un `ProviderError`. Fornitore per fornitore la tabella è
in [PROVIDERS.md](PROVIDERS.md#che-cosa-si-fa-da-qui).

```python
class Transport(ABC):                                    # l'interfaccia, per chi ne scrive uno
    name: str
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult: ...
    async def fetch_status(self, provider_id: str) -> TransportStatus: ...
    def parse_notification(self, payload: dict) -> Notification | None: ...
```

Del `SubmissionResult` si salvano:

| Campo | Che cosa dice |
|---|---|
| `status` | una delle [parole del pacchetto](#stati-normalizzati) |
| `provider_id`, `sdi_id` | gli identificativi del fornitore e di SdI, per chiedere lo stato |
| `filename`, `message`, `raw` | il nome del file, il motivo se c'è, la risposta com'è arrivata |
| `environment` | dov'è finito il documento |
| `transmitted` | il file partito davvero, quando non è quello consegnato (Fatture in Cloud ed Exact ne scrivono uno loro, bexio e SmartBill un PDF). `None` = è partito quello consegnato |
| `resumable` | il fornitore ha creato il documento e non l'ha mandato: si riprende con `resend`, che non ne crea un altro. C'è anche in `TransportStatus` |

## Canali inclusi

| Nome | Che cosa serve | Che cosa manda |
|---|---|---|
| `aruba` | `username`, `password` | la FatturaPA ad Aruba, firmata o no ([sotto](#aruba)) |
| `fattureincloud` | `api_key`, `company_id` | i dati della fattura: il file lo scrive Fatture in Cloud ([sotto](#fatture-in-cloud)) |
| `fattureincloud_xml` | `api_key`, `company_id` | come sopra, ma i dati li legge dalla FatturaPA già scritta: basta il file ([sotto](#fatture-in-cloud)) |
| `sdi` | come `fattureincloud` | è l'alias del canale SdI di serie: si sovrascrive con `register_transport("sdi", …)` |
| `hub`, `infocert`, `notartel`, `wolters_kluwer` | `base_url` e una credenziale | il documento a un'API REST qualunque ([sotto](#hub-configurabile)) |
| `pec`, `sdi_pec` | la casella PEC, `smtp_host`, `imap_host` | la FatturaPA a SdI, senza intermediari ([SDI.md](SDI.md)) |
| `sdicoop` | `base_url` e il certificato client | la FatturaPA a SdI, per i canali accreditati ([SDI.md](SDI.md)) |
| `ksef` | `api_key` (il token), `company_id` (il NIP) | l'FA(3) al KSeF polacco ([KSEF.md](KSEF.md)) |
| `verifactu` | il certificato, in `extra` | i registri VERI*FACTU all'AEAT ([SPAIN.md](SPAIN.md#verifactu)) |
| `peppol` | `base_url`, `api_key` | l'UBL al gateway di un access point ([sotto](#peppol-e-zucchetti)) |
| `zucchetti` | `base_url`, `api_key` | la FatturaPA al Digital Hub ([sotto](#peppol-e-zucchetti)) |
| `file`, `file_export`, `xml_export` | niente | scrive il file in `extra["output_dir"]`, restituisce i byte e non trasmette. Zero rete |
| `mock`, `sandbox` | niente | risponde da sé, coi controlli del paese ([MOCK.md](MOCK.md)) |

I fornitori con una scheda sono molti di più e quasi tutti passano da `hub`: si costruiscono con
`transport_for_provider`. Ciò che vale per un canale solo va in `extra`; `timeout` è il limite di ogni
richiesta, 30 secondi di serie.

**Due fatture con lo stesso nome di file.** `extra["overwrite"]` dice a `file` che cosa fare quando nella
cartella c'è già un altro documento con quel nome:

| `overwrite` | Che cosa fa |
|---|---|
| `False`, o assente con `environment=` | non tocca il primo e solleva `ValidationError` |
| `True` | lo sostituisce, per chi rigenera apposta la cartella |
| assente, senza `environment=` | lo sostituisce, come nella 0.12, con un avviso (`EInvoiceWarning`) |

Il rimedio è un progressivo nuovo (`FatturaPARenderer(progressivo_invio=…)`), perché SdI scarta un nome
ripetuto.

### Aruba

Nel file il trasmittente deve essere Aruba: con un altro risponde 0094. `EInvoiceEngine` lo mette da
solo; chi scrive il documento a parte passa `transmitter=transport.transmitter`, come nell'esempio in
cima. Un file con un altro trasmittente si ferma prima di partire.

Aruba ammette un accesso al minuto per indirizzo IP, 30 invii e 12 ricerche al minuto, e ha una quota
oraria che riparte a ogni nuovo tentativo. I trasporti dello stesso processo condividono il token.

| Chiave di `extra` | A che cosa serve |
|---|---|
| `sign_credential`, `sign_domain` | la firma automatica di Aruba, per chi l'ha nell'account |
| `sender_piva` | per un TD26, quale delle due parti è il mittente (`IT99999999999`) |
| `skip_extra_schema` | salta i controlli di Aruba oltre allo schema. SdI li fa comunque |
| `auth_url` | l'indirizzo dell'accesso, se è diverso da quello pubblico |

**Le fatture ricevute** arrivano con `received(since=…)`, una alla volta e col loro file. Un'utenza Premium
indica in `company_id` la partita IVA di chi riceve. `received_at` è il giorno in cui Aruba ha recepito la
fattura. Anche scaricare un file è una ricerca: al limite `received` aspetta un minuto e riprende, mentre una
chiamata sola (`list_received`, `fetch_received`) solleva `RateLimited`.

`fetch_evidence(id)` scarica le ricevute di SdI di una fattura inviata, `fetch_received_notifications(id)` le
notifiche di una ricevuta. Un ufficio pubblico risponde con `send_response(id, "accepted")` o `"refused"`, entro
15 giorni. `send_outcome` indica una sola fattura di un file che ne porta più d'una, e `outcome_status` dice
com'è finita. Nella Demo `simulate_received_invoice(partita_iva)` fa arrivare una fattura d'esempio.

### Fatture in Cloud

I trasporti sono due, perché le integrazioni sono due. `fattureincloud` parte dall'`Invoice`, ed è giusto
quando il documento nasce lì. `fattureincloud_xml` parte dalla FatturaPA già scritta e salvata, e legge da
quella i dati.

In tutti e due i casi l'API riceve i **dati**, e la FatturaPA che va a SdI la scrive Fatture in Cloud: «doesn't
let you send your XML as-is to the SDI»
([documentazione](https://developers.fattureincloud.it/docs/guides/externally-generated-xml/), letta il
26/12/2026). Il trasporto crea il documento, scarica il file che ne esce, lo confronta e lo manda solo se
tipo, numero, data, cedente, totale e IVA coincidono. Il documento da conservare è quello:
`result.transmitted`, e come testo `result.raw["xml"]`. Fino alla 0.12 `fattureincloud_xml` chiamava un
percorso che l'API non ha, e non consegnava niente.

- Il numero comincia con un intero (`107`, `107/FPA`) e la fattura ha almeno un `Payment`.
- Passano sconti, bollo, scissione dei pagamenti, più scadenze, una ritenuta d'acconto e un'altra ritenuta, la
  rivalsa INPS e due casse, un allegato, ordini, contratti, fatture e documenti di trasporto collegati.
- Ciò che da qui si perderebbe (autofatture, semplificate, valute diverse dall'euro, Enasarco, più allegati, più
  modalità di pagamento, peso e aspetto dei beni) ferma l'invio con un `ValidationError` che lo nomina e dice che
  cosa fare, prima di creare qualcosa.
- Se l'account ha più aliquote per la stessa IVA si indica quale:
  `extra={"vat_ids": {"22": 0, "N4": 1234}}`.
- Se il documento è stato creato e l'invio a SdI no, il risultato ha `status="error"`, l'id in
  `provider_id` e `resumable=True`. `resend` riparte da quel documento e non ne crea un altro; chi ha solo
  l'id usa `send_existing(id)`.

**Le fatture ricevute** stanno in due sezioni, da registrare e registrate, e `received(since=…)` le legge tutte
e due. Il token deve avere il permesso `received_documents:r`.

- Quando una persona registra la fattura nel pannello il suo identificativo cambia, da `pending/{id}` a `{id}`.
  La si riconosce da `sender`, `number` e `issued_on`.
- `extra={"received_sections": [...]}` sceglie le sezioni. Di norma sono `pending/agyo`, `expense` e
  `passive_credit_note`; ci sono anche `self_invoice`, `pending/mail` e `pending/browser`.
- Le richieste sono 300 ogni cinque minuti, e lì `received` aspetta. Alla quota dell'ora (1.000) si ferma con
  `RateLimited`.
- Le ricevute di SdI non si scaricano: l'API ne dà lo stato e il motivo, che sono in `fetch_status`.

### Gli altri intermediari italiani

Un account può tenere più aziende. Senza `company_id` si leggono le fatture ricevute da tutte, con
`company_id` solo quelle dell'azienda.

| Fornitore | `company_id` | Ricevute di SdI | Che cosa segna una fattura come letta |
|---|---|---|---|
| `fattura_elettronica_api` | una partita IVA | una, quella che il servizio tiene | non è pubblicato |
| `infocert` | partita IVA e codice fiscale, separati da una virgola | tutte | niente |
| `invoicetronic` | partita IVA, codice fiscale o il numero dell'azienda in Invoicetronic | tutte | scaricarla: `received(confirm=True)` dà solo le nuove |
| `openapi_it` | partita IVA e codice fiscale, separati da una virgola | sì | scaricarla, e anche averla annunciata al callback |

Dove niente dice che cosa è già stato letto si riparte da `since`, tornando indietro di qualche giorno, e si
riconoscono i doppioni da `provider_id`. InfoCert manda anche l'esito committente, con `send_response`.

### Programmi di contabilità

`bexio`, `exact` e `smartbill` non ricevono un file: la fattura la scrivono loro dai **dati**, come Fatture in Cloud.
Ciò che non sanno portare ferma l'invio con un `ValidationError` che lo nomina, e il documento da conservare è quello
che scrivono, in `result.transmitted`: un PDF, o l'XML se fra i documenti di Exact c'è. Gli altri ricevono il file.

| Fornitore | Credenziali | In `extra` |
|---|---|---|
| `bexio` (CH) | `api_key`, il token OAuth2 | facoltativi: i numeri che le voci hanno nell'account (`tax_ids`, `unit_ids`, `payment_type_ids`, `contact_ids`), `create_contacts`, `position_fields`, `extra_fields`, `email` |
| `exact` (NL, BE) | `api_key`, il token OAuth2; `company_id`, il numero dell'azienda: `divisions()` dice quali sono | facoltativi: `send_via`, `accept_number`, i codici che le voci hanno nell'azienda (`journal`, `item`, `item_codes`, `vat_codes`, `account_codes`), `create_accounts`, `extra_fields` |
| `smartbill` (RO) | `username` (l'email), `password` (il token), `company_id` (il CIF) | facoltativi: i nomi che le voci hanno nell'account (`units`, `tax_names`), `extra_fields` |
| `sage` (FR) | `client_id`, `client_secret`, `company_id` (l'UUID del dataset) | `access_point_id`, se i punti di accesso sono più d'uno |
| `datev` (DE) | `api_key`, il token OAuth2; `company_id` (l'ID TRAFFIQX); `client_id` | `app_name`, il nome dell'app nel portale; `view_pdf`, per una UBL o una CII; `preferred_format`, facoltativo |
| `fattura_per_tutti` (IT) | `api_key`, `password` | niente |

Il token di bexio, di DATEV e di Exact nasce dal consenso di un utente, e lo rinnova chi integra. Quello di Exact
vale dieci minuti.

**Il numero lo dà il programma.** Una fattura parte se porta già il prossimo:

```python
bexio = transport_for_provider("bexio", environment="production", api_key="…")
number = await bexio.next_number()              # "RE-00042". None: la numerazione automatica è spenta

smartbill = transport_for_provider("smartbill", environment="production",
                                   username="…", password="…", company_id="RO12345678")
await smartbill.next_numbers()                  # {"FCT": 108}: la prossima fattura è la FCT108
```

- **bexio** crea una bozza, la confronta con la fattura e la emette. Se l'emissione si ferma il risultato ha
  `resumable=True`, e `resend` riprende quella bozza. Al cliente arriva con l'email di bexio, chiesta con
  `extra={"email": {"subject": "…", "message": "… [Network Link]"}}` o con `send_email(id, …)`, oppure col PDF. Per
  eBill e per le note di credito l'API non ha una chiamata; `cancel(id)` annulla una fattura.
- **Exact Online** crea una fattura aperta, la confronta e la registra mandandola con Peppol, o come dice
  `extra["send_via"]`. Quale sarà il prossimo numero non lo dice: con `extra={"accept_number": True}` vale il suo, che
  torna in `raw["InvoiceNumber"]`; altrimenti una fattura che ne riceve un altro resta aperta, e si riprende con
  `resend`. Registro, codice IVA, articolo e cliente li cerca nell'azienda, e dove non ce n'è uno solo chiede quale.
  Per il Belgio `base_url="https://start.exactonline.be"`.
- **SmartBill** manda la fattura a e-Factura da solo se nell'account è acceso l'invio automatico, altrimenti quando
  una persona lo chiede. L'esito di ANAF la sua API non lo dà: `fetch_status` risponde `unknown`. Una nota di credito
  storna per intero una fattura dell'account. Più di 30 chiamate in dieci secondi bloccano il token per dieci
  minuti, e un invio ne fa quattro.
- **Sage** vuole una UBL completa di ciò che chiedono le regole francesi: che cosa manca lo dice un avviso
  (`EInvoiceWarning`). A una fattura ricevuta si risponde con `send_response(id, "refused", reason="DOUBLON")`, e
  `"collected"` dice che una inviata è stata incassata.
- **DATEV** vuole accanto a una UBL o a una CII la copia leggibile, un PDF/A-3: la scrive la funzione in
  `extra["view_pdf"]`, che riceve la fattura e restituisce i byte. Un PDF ZUGFeRD parte da solo. Da conservare è la
  fattura che spedisce DATEV: `fetch_evidence(id)`, quando lo stato è «sent».
- **Fattura per tutti** può riscrivere il file prima di mandarlo a SdI, e quello da conservare è in
  `fetch_evidence(id)`. Chiave e password viaggiano dentro l'indirizzo, perché l'API non ha un altro modo: un proxy
  che registra gli indirizzi le vede.

Nel simulatore l'account è di comodo, e accanto ai suoi codici ha quelli scritti in `extra`: chi ha già configurato
bexio o Exact prova con la stessa configurazione. `extra={"simulated_account": {…}}` di bexio e di Exact, ed
`extra={"simulated_series": {"FCT": 108}}` di SmartBill, gli danno le voci e la numerazione di quello vero. Senza, ciò
che in produzione fermerebbe una fattura di Exact si legge in `result.message`.

### Piattaforme francesi, Saphety, Sovos e Avalara

| Canale | Credenziali | In `extra` |
|---|---|---|
| `docaposte` (FR) | `client_id`, `client_secret`, `username`, `password` | facoltativo: `extra_fields`, le opzioni di Maileva per la posta e per il portale |
| `esker` (FR) | `client_id`, `client_secret` | facoltativo: `headers`, con `Organization-Id` per chi ha più organizzazioni |
| `iopole` (FR) | `client_id`, `client_secret`; `company_id`, l'UUID del cliente | in produzione `auth_url`: Iopole non lo pubblica, e va chiesto |
| `pennylane` (FR) | `api_key` | `headers` con `X-Company-Id`, per il token di uno studio |
| `saphety` (PT) | `username`, `password`; `company_id`, la partita IVA (`PT…`) | niente |
| `sovos` (DE, FR, IT) | `client_id`, `client_secret`; `company_id`, la partita IVA (`DE…`, `FR…`, `IT…`) | facoltativi: `erp_system_id`, `inbound_erp_system_id`, i gestionali configurati presso Sovos |
| `avalara` (più paesi) | `client_id`, `client_secret`, `country_code`, `country_mandate` | `output_data_format`, dove l'obbligo lo fa scegliere |

Tutti ricevono, e tranne Avalara mandano la risposta a una fattura ricevuta.

**Una fattura fra imprese francesi** si scrive come dice [RENDERERS.md](RENDERERS.md#una-fattura-fra-imprese-francesi).
Prima di mandarla il pacchetto cerca nel file ciò che le regole di FNFE-MPE respingono di sicuro: cadre, note, date,
importi, aliquote, righe, allegati, indirizzi. Con Esker l'invio si ferma con un `ValidationError`, perché lì una
fattura respinta brucia il suo numero. Con Docaposte, Iopole, Pennylane, Sage e Sovos parte, e lo dice un avviso
(`EInvoiceWarning`). Una nota di credito nomina in `references` la fattura che corregge, con numero e data. Una nota
di debito in Francia non è ammessa. Per una fattura già pagata e per una in un'altra valuta il pacchetto non scrive
ancora tutto ciò che quelle regole chiedono.

**La risposta** a una fattura ricevuta, e l'incasso di una mandata:

```python
from decimal import Decimal

await transport.send_response(id, "refused", reason="DOUBLON", note="Facture déjà reçue")
await transport.send_response(id, "paid", amount=Decimal("600.00"))    # senza amount: ciò che resta da pagare
await transport.send_response(id, "collected")                         # la dice chi vende
```

| Parola | In Francia | Motivo |
|---|---|---|
| `acknowledged`, `in_process` | 204, prise en charge | no |
| `accepted` | 205, approuvée | no |
| `partly_accepted` | 206, approuvée partiellement | sì |
| `disputed` | 207, en litige | sì |
| `under_query` | 208, suspendue | sì |
| `refused` | 210, refusée | sì |
| `paid` | 211, paiement transmis | no |
| `collected` | 212, encaissée | no |

Docaposte, Esker, Iopole, Sage e Sovos le mandano tutte, col motivo in codice francese (`DOUBLON`, `CMD_ERR`); Sovos
solo per un'azienda francese. Chi rifiuta o sospende può spiegarsi in `note`, e con Sovos deve. Pennylane ha
`accepted`, `disputed` e `refused`, con motivi suoi; Saphety `accepted`, `refused` e `paid`.

- **Esker** ricava lo stato da messaggi che arrivano tutti insieme: chi manda molte fatture legge una volta al giorno
  `outcomes(since=…)`, invece di chiedere lo stato di ognuna.
- **Sovos** tiene gli esiti e gli arrivi sette giorni fra le notifiche. Dopo, a una fattura si risponde dando il file:
  `respond_to(file, "accepted")`.
- **Avalara** converte la UBL per il paese. `mandates("FR")` elenca gli obblighi di un paese, coi formati fra cui
  scegliere `output_data_format`, e `fetch_evidence(id)` dà l'originale nel formato del paese e le ricevute: la loro
  guida chiede di conservarli.
- **Iopole** e **Pennylane** controllano una fattura dopo averla presa: un file sbagliato risulta respinto più tardi,
  nello stato.

### Peppol e Zucchetti

`peppol` manda un UBL (`get_renderer("ubl")`). Mittente e destinatario sono i partecipanti scritti nel
documento: `endpoint_scheme` ed `endpoint_id` di chi vende e di chi compra, o quelli ricavati dalla
partita IVA. Si correggono con `extra["sender_id"]` (`0211:IT…`) e `extra["receiver_scheme"]`.

Nessuno dei due ha un contratto pubblico. La forma è quella consueta (un POST col file in base64, un GET
per lo stato) e va confrontata con la documentazione dell'account. Se i percorsi sono altri si usa
`hub`, che li prende dalla configurazione.

## Hub configurabile

L'Italia ha una coda lunga di intermediari SdI (InfoCert Legalinvoice HUB, Notartel, Wolters Kluwer Fattura SMART,
ogni software house regionale), e si somigliano: una credenziale, un POST col documento dentro un campo, un GET per lo
stato. Cambiano i **nomi**. Un modulo per ognuno sarebbe codice scritto su contratti che da qui non si possono provare,
da rincorrere a ogni loro rilascio. Questo trasporto prende i nomi da `extra`: **integrarne uno è configurazione, non un
rilascio**.

```python
from einvoice import TransportConfig, get_transport

transport = get_transport("hub", TransportConfig(
    name="intermediario", environment="production",
    base_url="https://api.intermediario.example/v1", api_key="…",
    extra={"upload_path": "/documents", "content_field": "file", "status_path": "/documents/{id}"},
))
```

Ogni chiave ha un valore di serie, quello della convenzione più diffusa: a un hub che la rispetta bastano `base_url` e
una credenziale. Il nome di un campo può essere un percorso: `attachment.nome` è `{"attachment": {"nome": …}}`.

La scheda di un fornitore porta già i suoi nomi e il suo indirizzo, quello di prova compreso, e basta chiamarlo per nome
(`TransportConfig(name="openapi_it", …)`). Ciò che si passa in `extra` vince su quelli e lascia gli altri. Senza
`environment=`, come nella 0.12, un `base_url` diverso da quello della scheda porta a un hub coi valori di serie.

**L'invio**

| Chiave | Di serie | Che cosa dice |
|---|---|---|
| `upload_path` | `/invoices` | il percorso del POST, dopo `base_url` |
| `body_format` | `json` | come viaggia il file: `json` dentro un campo, `xml` com'è, `multipart` come parte di un modulo |
| `content_type` | `application/xml` | il tipo dichiarato con `xml` |
| `content_field` | `content` (`file` con `multipart`) | il campo col file |
| `content_encoding` | `base64` | `text` per chi vuole il testo dell'XML dentro il JSON |
| `filename_field`, `company_field` | `filename`, `companyId` | i campi col nome del file e con `company_id`. `""` li toglie |
| `extra_fields` | `{}` | altri campi, uniti al corpo a ogni livello |
| `document_types` | `invoice`, `credit_note` | le parole del fornitore per `{document_type}` |
| `headers` | `{}` | intestazioni di ogni richiesta |

`headers` ed `extra_fields` possono contenere `{company_id}`, `{username}` e ogni altro nome della
configurazione, `extra` compreso. In `extra_fields` e nel percorso vale anche `{document_type}`, e nel
percorso `{idempotency_key}`. Un segnaposto senza valore ferma il trasporto alla costruzione.

**L'accesso**

| Chiave | Di serie | Che cosa dice |
|---|---|---|
| `auth_scheme` | `bearer`; `basic` con soli utente e password | `bearer`, `apikey`, `basic` oppure `oauth2` |
| `auth_header` | `X-API-Key` | l'intestazione della chiave con `apikey` |
| `token_path` | nessuno | con `oauth2`, il percorso che dà il token. Serve sempre |
| `auth_url` | `base_url` | l'indirizzo dell'accesso, se è un altro |
| `token_fields` | `{}` | altri campi della richiesta (`scope`, `audience`) |
| `token_auth` | `body` | `basic` per le credenziali nell'intestazione, `fields` se stanno solo in `token_fields` |
| `token_format`, `token_field` | `form`, `access_token` | per chi vuole un JSON o chiama il token in un altro modo |

Con `oauth2` identificativo e segreto dell'applicazione sono `client_id` e `client_secret`, oppure
`username` e `password`. Il token si riusa finché vale e si richiede dopo un `401`. Chi ne ha già uno lo
passa come `api_key`.

**La risposta e lo stato**

| Chiave | Di serie | Che cosa dice |
|---|---|---|
| `id_field`, `sdi_id_field` | i nomi più comuni | dove stanno l'identificativo e l'`IdentificativoSdI` |
| `id_header` | nessuna | l'identificativo è in un'intestazione (`Location`) |
| `answer_format` | `json` | `xml` per chi risponde così |
| `error_field` | nessuno | gli errori di un rifiuto arrivato con un 200 |
| `status_path` | `/invoices/{id}` | il percorso dello stato |
| `status_field`, `message_field` | i nomi più comuni | dove stanno la parola dello stato e il motivo |
| `status_map` | `{}` | le parole del fornitore: `{"IN_CODA": "pending"}` |
| `status_latest_by`, `status_items` | nessuno, `data` | lo stato è una cronologia: il campo con la data, e dove sta l'elenco |

Gli stati si riconoscono in italiano, in inglese e con la sigla di SdI: `consegnato`, `delivered` e `RC`
sono `delivered` (`accepted` senza `environment=`, come nella 0.12). La parola del fornitore resta in `sdi_status`, utile
all'assistenza. Se la scheda dice che lo stato non si può rileggere, `fetch_status` risponde `unknown` senza chiamare
nessuno.

**Le notifiche**

| Chiave | Che cosa dice |
|---|---|
| `notification_status_field` | dove sta l'esito |
| `notification_message_field` | dove sta il motivo, se è altrove |
| `notification_id_field` | dove sta l'identificativo restituito da `transmit` |
| `notification_match` | quali notifiche parlano di un documento inviato: `{"event": "invoice.updated"}` |

**Ricevere, le prove, le risposte.** Un hub proprio le ha se `extra` dice come: `inbox`, `evidence`, `responses`
([RECEIVING.md](RECEIVING.md#con-un-hub-proprio)).

**Oltre l'hub.** Un invio in più chiamate, un servizio SOAP, un documento dentro una busta del fornitore vogliono un
adattatore. Il pacchetto ne ha uno per ognuno dei fornitori che lavorano così, e `transport_for_provider` lo sceglie da
solo. Dove manca ancora la scheda lo dice (`missing_adapter`), e con `environment=` il trasporto si ferma alla costruzione,
con il motivo.

## Quando un invio non riesce

| Errore | `reason` | Si può rimandare | Quando |
|---|---|---|---|
| `CredentialsRejected` | `credentials_rejected` | no | 401, 403, 407, un accesso respinto |
| `RateLimited` | `rate_limited` | dopo `retry_after` secondi | 429, o 403 con `Retry-After` |
| `ProviderUnreachable` | `unreachable` | sì | la connessione non si apre, l'accesso non risponde, 503 |
| `DocumentRejected` | `document_rejected` | corretto | 400, 409, 413, 415, 422, o un rifiuto dentro un 200 |
| `OutcomeUnknown` | `outcome_unknown` | solo dopo `recover` | la risposta si perde, 500, 502, 504, una risposta che non è dell'API. Con `environment=` anche un «ricevuto» senza l'identificativo che il fornitore promette |
| `ProviderError` | `provider_error` | no | il resto: un percorso sbagliato (404), un redirect, una risposta che non si legge |

Discendono tutti da `ProviderError`, che porta `reason`, `retryable`, `retry_after`, `raw` e lo `status`
di prima (`unknown` per `OutcomeUnknown`, `error` per gli altri). `reason` è uguale per tutti i canali;
`code` è il codice del fornitore, dove l'adattatore lo legge: `0012` di Aruba, `EI03` di SdICoop, `4112`
dell'AEAT, `535` del server di posta. Che cosa fare, caso per caso, è in
[TROUBLESHOOTING.md](TROUBLESHOOTING.md#linvio-non-riesce).

Un documento preso e respinto subito ha già un identificativo: lì la risposta è un `SubmissionResult`
con `status` `rejected` o `error`, e il motivo in `message`.

Le regole di ogni richiesta:

- **Un invio non si ripete da solo.** Si ripetono solo le letture, al massimo due volte.
- **`Retry-After` si rispetta.** Fino a 5 secondi si aspetta qui; un'attesa più lunga torna in
  `retry_after`. Dove insistere allunga il blocco (Aruba) un 429 non si ripete.
- **I segreti non entrano negli errori.** Credenziali, intestazioni e campi con password e token sono
  mascherati nel messaggio e in `raw`.
- **I redirect non si seguono**, e un indirizzo senza TLS è rifiutato, tranne su questa macchina.
- **Una risposta di una forma inattesa è un errore del pacchetto**, mai un `AttributeError`: dopo un
  invio è `OutcomeUnknown`, in lettura `ProviderError`. La causa è in `__cause__`.

## Riprendere un invio dall'esito sconosciuto

Il documento può essere arrivato, e mandarne un altro farebbe due fatture. La strada è una per tutti i
canali:

```python
from einvoice import OutcomeUnknown

try:
    result = await transport.transmit(rendered, invoice)
except OutcomeUnknown as exc:
    save(rendered, exc.raw)                       # dopo qualche minuto:
    found = await transport.recover(rendered, invoice, raw=exc.raw)
    if found.result is not None:
        result = found.result                     # era arrivato
    elif found.safe_to_resend:
        result = await transport.transmit(rendered, invoice)
    else:
        ask_a_person(found.message)
```

`resend` fa i due passi insieme, per chi ha deciso di riprovare: cerca, e manda se non trova o se da lì non si può sapere.

`recover` chiede e non manda mai niente. `rendered` è **lo stesso** file dell'invio: lo si riconosce dal
nome e dal contenuto. `found.state` vale `received`, `not_received` o `unknown`. Dice `not_received` solo
se il fornitore ha mostrato l'elenco e il documento non c'è: una risposta senza elenco è un
`ProviderError`, e si riprova `recover`. Con `EInvoiceEngine` il file partito è in `exc.attempt.rendered`, e
la fattura resta in `sent`: una notifica può ancora muoverla.

**Il doppione lo riconosce SdI**: scarta con `00002` un nome di file già usato e con `00404` una fattura che ha già
(stesso cedente, tipo, anno e numero). Per questo un nuovo tentativo dopo un esito sconosciuto si fa con lo **stesso** nome
di file, e un file corretto dopo uno scarto ne vuole uno nuovo.

**Un documento creato e non mandato.** Dove il fornitore prima crea la fattura e poi la manda (Fatture in Cloud, bexio,
Exact) il giro può fermarsi a metà. Il risultato ha `resumable=True`, e `resend` riparte da quel documento invece di crearne
un altro.

**Un invio interrotto** è lo stesso caso: `asyncio.wait_for` che scade, una richiesta web annullata perché il
browser si è chiuso, un processo che si ferma. Chi interrompe riceve la sua eccezione, non un
`OutcomeUnknown`. Se il documento era già partito lo dicono un avviso nel log `einvoice.transport` e, con
`EInvoiceEngine`, il `Lifecycle` passato a `process`, che è in `sent`. Se non era partito non parte più,
nemmeno via PEC. Per questo il file si salva prima di `transmit`, e alla ripresa si chiama `recover`:
[INTEGRATION.md](INTEGRATION.md#3-emettere-prima-si-salva-poi-si-trasmette).

| Canale | Come si viene a sapere |
|---|---|
| Aruba, Fatture in Cloud | si cerca il documento, per numero e data |
| KSeF | si cerca l'impronta del file nella sessione dell'invio |
| PEC | si leggono le ricevute nella casella |
| SdICoop | arrivano le ricevute sul proprio endpoint. Rimandare lo stesso file è sicuro: SdI scarta un nome ripetuto |
| VERI*FACTU | si rimandano gli stessi registri: l'AEAT riconosce quelli che ha |
| hub | con la ricerca o la chiave di idempotenza che il fornitore documenta |
| Peppol, Zucchetti, gli altri hub | nel pannello del fornitore |

**La chiave di idempotenza** viaggia da sola dove il fornitore la documenta. Dipende dal contenuto del
file: lo stesso documento ha la stessa chiave anche dopo un riavvio, uno corretto ne ha un'altra. Quali
fornitori la usano, e quali permettono di cercare un documento, è in
[PROVIDERS.md](PROVIDERS.md#esiti-limiti-e-riprese).

## Stati normalizzati

| `status` | Significa |
|---|---|
| `exported` | scritto su un file, non trasmesso |
| `submitted` | preso dal fornitore |
| `pending` | in lavorazione |
| `delivered` | consegnato. Una pubblica amministrazione può ancora rifiutarlo |
| `accepted` | accettato da chi compra, o scaduti i termini per rifiutarlo |
| `rejected` | scartato da SdI, o rifiutato da chi compra |
| `not_delivered` | non recapitato. Per SdI la fattura è emessa: il cliente la trova nella sua area riservata |
| `error` | il fornitore non è riuscito a mandarlo |
| `unknown` | non si sa |

## Notifiche (esiti) → macchina a stati

L'indirizzo che riceve le notifiche è pubblico. Prima di leggerne una si verifica chi la manda, sul corpo
**com'è arrivato**, in byte.

```python
from einvoice import WebhookRejected, verify_webhook

async def notifications(request):
    try:
        verified = verify_webhook("b2brouter", body=await request.body(),
                                  headers=request.headers, secret=SECRET)
    except WebhookRejected:
        return Response(status_code=401)
    notification = transport.parse_notification(verified.json())
    if notification is not None:
        find_lifecycle(notification.provider_id, notification.sdi_id).apply(notification)
    return Response(status_code=200)
```

- Come si firma lo dice la scheda del fornitore. Il confronto è a tempo costante e una firma troppo
  vecchia non vale. Durante un cambio di segreto si passano tutti e due: `secret=[nuovo, vecchio]`.
- Dove una firma non è documentata `verify_webhook` solleva `ProviderConfigError`. La notifica vale
  come avviso, e lo stato si legge con `fetch_status`.
- Fatture in Cloud manda un gettone (JWT) che non copre il contenuto: si passa `audience`, l'indirizzo
  del proprio endpoint, si ricorda `verified.claims["jti"]` per scartare i doppioni e si rilegge lo
  stato.
- `notification.provider_id` è l'identificativo restituito da `transmit`, o `None` se la notifica non
  lo porta.
- Le notifiche arrivano doppie, in ritardo e fuori ordine. `Lifecycle.apply` non torna indietro: quelle
  che non spostano niente restano in `audit_trail()` con `ignored`.

Dei tipi, `DELIVERED` è la ricevuta di consegna (RC), `REJECTED` lo scarto (NS), `NOT_DELIVERED` la
mancata consegna (MC, AT), `OUTCOME` e `CUSTOMER_OUTCOME` l'esito del committente (NE, EC),
`DEADLINE_PASSED` la decorrenza dei termini (DT), `RECEIPT` una presa in carico.

## Log e metriche

```python
def record(event):
    metrics.timing("einvoice.request", event.duration, tags=[event.transport, event.environment])

transport = transport_for_provider("aruba", environment="production", username="…", password="…",
                                   on_request=record)
```

Un `RequestEvent` per ogni richiesta: `transport`, `environment`, `method`, `host`, `path`, `status`,
`duration`, `attempt`, `error`. Nel percorso gli identificativi diventano `{…}`; intestazioni, corpo e
parametri non ci sono. Le stesse cose vanno al logger `einvoice.transport`, livello `INFO`.

`httpx` scrive una riga sua per ogni richiesta, con l'indirizzo intero. Per spegnerla:
`logging.getLogger("httpx").setLevel(logging.WARNING)`.

## Firma e conservazione

```python
class Signer(Protocol):
    def sign(self, content: bytes, *, filename: str) -> tuple[bytes, str]: ...   # → CAdES .p7m

class ArchiveStore(Protocol):
    async def store(self, rendered, invoice, *, result=None) -> str: ...         # → un riferimento
```

Si passano a `EInvoiceEngine`. `P12Signer` firma con un certificato qualificato in un file PKCS#12
([SIGNING.md](SIGNING.md)). `FileArchive("/dir")` scrive i documenti in una cartella: serve in sviluppo e
**non** è conservazione a norma.

L'archivio riceve `result.document`: il file partito davvero, anche quando lo ha scritto il fornitore. Viene dopo
l'invio. Se non riesce, `process` restituisce lo stesso il risultato, con
`archive_ref` vuoto e l'eccezione in `archive_error`: si riprova l'archivio, non l'invio.

## Aggiungere un canale

Se si accede con una credenziale e si manda il documento con una richiesta sola, basta una scheda per
`hub` ([PROVIDERS.md](PROVIDERS.md#aggiungere-un-fornitore)). Un adattatore serve quando il giro è
diverso.

```python
from urllib.parse import quote

from einvoice import OutcomeUnknown
from einvoice.transport import SubmissionResult, Transport, TransportStatus, register_transport

WORDS = {"consegnata": "delivered", "scartata": "rejected", "in coda": "pending"}


class MyTransport(Transport):
    name = "intermediario"

    def __init__(self, config):
        super().__init__(config)
        self.base = self.route(self.config.base_url, live="https://api.intermediario.example/v1",
                               test="https://prova.intermediario.example/v1")
        self.headers = {"Authorization": f"Bearer {self.config.api_key}"}

    async def transmit(self, rendered, invoice):
        answer = await self.request_json("POST", f"{self.base}/invoices", headers=self.headers,
                                         json={"xml": rendered.content.decode("utf-8")})
        if not answer.get("id"):
            raise OutcomeUnknown("La risposta non porta un identificativo", raw=answer)
        return SubmissionResult(transport=self.name, status="submitted", provider_id=str(answer["id"]),
                                filename=rendered.filename, raw=answer)

    async def fetch_status(self, provider_id):
        answer = await self.request_json("GET", f"{self.base}/invoices/{quote(provider_id, safe='')}",
                                         headers=self.headers)
        word = answer.get("stato")
        return TransportStatus(transport=self.name, provider_id=provider_id, sdi_status=word,
                               status=WORDS.get(word, "unknown"), raw=answer)


register_transport("intermediario", MyTransport)
```

- `self.route` sceglie l'indirizzo dell'ambiente chiesto. In prova rifiuta ogni indirizzo che non sia
  `test` o `sandbox_base_url`; senza `test` il canale non ha un ambiente di prova.
- `self.request_json` manda la richiesta con le regole di questa pagina: i controlli dell'ambiente, i
  log, nessun invio ripetuto, gli errori distinti per causa. L'accesso si chiede con `access=True`.
- Chi ha bisogno di altro apre le connessioni da `self.wire` (`http`, `smtp`, `imap`), che ha gli stessi
  controlli. Quelle aperte altrove non ne hanno, e il risultato non dice in che ambiente è finito.
- `recover`, `check_access` e `parse_notification` si scrivono dove il fornitore li permette. Senza
  `recover`, dopo un esito sconosciuto si controlla nel suo pannello.
- Il simulatore non conosce questo adattatore: per provarlo senza rete gli si passa un filo proprio,
  `wire=`, con `simulated = True`.

## Che cosa è verificato

Le prove ricostruiscono le richieste dalla documentazione pubblica di ogni fornitore, letta il giorno
scritto nella sua scheda. Nessuna chiamata a un fornitore ne fa parte: il primo invio con le proprie
credenziali si fa nell'ambiente di prova, dopo `einvoice check-provider`
([CLI.md](CLI.md#controllare-un-fornitore)).
