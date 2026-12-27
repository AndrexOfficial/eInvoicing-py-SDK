# Il simulatore dei fornitori

`einvoice.simulator` risponde al posto del fornitore: Aruba, Fatture in Cloud, KSeF, la PEC, le
piattaforme con un'API. L'adattatore è quello di produzione: scrive le stesse richieste, legge le
stesse risposte, solleva gli stessi errori. Niente esce dalla macchina e non servono credenziali.

Serve alle prove automatiche, a riprodurre un difetto e a cominciare quando il fornitore non ha un
ambiente di prova.

| Che cosa si vuole provare | Con che cosa |
|---|---|
| regole, stati e tempi di una rete fiscale, senza un fornitore | il trasporto `mock` ([MOCK.md](MOCK.md)) |
| la strada fino al fornitore: richieste, errori, attese, notifiche | il simulatore |
| il collegamento vero: account, certificati, permessi | la sandbox del fornitore ([ENVIRONMENTS.md](ENVIRONMENTS.md)) |

Gli adattatori usano `httpx` anche qui: serve l'extra `providers`. KSeF e le notifiche firmate con una
chiave privata vogliono anche `signing` ([installazione](QUICKSTART.md#installazione)).

## Partire in cinque righe

`invoice` è la fattura di [QUICKSTART.md](QUICKSTART.md).

```python
import asyncio

from einvoice import EInvoiceEngine, get_renderer, transport_for_provider

transport = transport_for_provider("aruba", environment="simulator", scenario="rejected:00404")
engine = EInvoiceEngine(get_renderer("fatturapa"), transport)
result = asyncio.run(engine.process(invoice))
status = asyncio.run(transport.fetch_status(result.submission.provider_id))
print(result.submission.environment, status.status)      # → simulator rejected
```

In produzione cambiano `environment` e le credenziali. Senza `scenario` succede ciò che la rete
farebbe con quel documento. `environment="test"` arriva qui da solo, quando la prova non si può fare
dal fornitore ([ENVIRONMENTS.md](ENVIRONMENTS.md#una-prova-con-qualunque-fornitore)). In CI basta la variabile `EINVOICE_ENVIRONMENT=simulator`: ha il
simulatore anche il codice che chiede una prova con `sandbox=True`
([ENVIRONMENTS.md](ENVIRONMENTS.md#linterruttore-per-staging-e-ci)).

## Scegliere che cosa succede

Uno scenario è un **esito fiscale**, un **guasto del canale**, un **modificatore**, o più pezzi
uniti da `+`:

```text
nome[:argomento][*volte][@operazione]

rejected:00404                          scarto con quel codice
rate_limited:30@status                  un 429 alla prima lettura dello stato
server_error*2+delivered                due 503, poi l'invio passa ed è consegnato
```

L'elenco lo stampa anche `einvoice simulator --scenarios`.

### Esiti fiscali

Li decide la rete simulata di [MOCK.md](MOCK.md#scenari), con le regole del paese: un documento
sbagliato è scartato anche se si era chiesto `delivered`.

| Scenario | Che cosa succede | Su SdI |
|---|---|---|
| `auto` | ciò che la rete farebbe con quel documento | |
| `delivered` | consegnata | `RC` |
| `accepted` · `refused` | la risposta di chi la riceve | `NE`, solo dalla PA |
| `rejected` | scartata; l'argomento è il codice, o più codici separati da virgole | `NS` |
| `not_delivered` | recapito impossibile | `MC`, e `AT` per la PA |
| `late_delivery` | recapito fallito, poi riuscito | `MC` e `RC`, solo per la PA |
| `deadline_passed` | nessuna risposta entro i termini | `DT`, solo per la PA |
| `paid` | accettata e pagata | |
| `cancelled` | annullata dopo la registrazione | |
| `duplicate` | già trasmessa | `NS` con `00404` |
| `unknown_recipient` | il destinatario non esiste | `NS` con `00311` |
| `stuck` | presa in carico e mai elaborata | niente |

`simulated_scenarios("aruba")` è lo stesso elenco per un fornitore, con le descrizioni: serve a una
pagina che lo fa scegliere.

Una rete che non prevede un esito lo riporta al più vicino: un cliente privato non risponde, quindi
su SdI `accepted` finisce in `delivered`. Un fornitore può accorgersi di un doppione prima della
rete: con `duplicate` Aruba risponde che ha già il file, e l'adattatore ritrova il primo.

Come lo si viene a sapere dipende dal fornitore, qui come in produzione: rileggendo lo stato, con una
notifica o nella risposta all'invio. Billit dà l'esito nella risposta, quindi uno scarto è un
`DocumentRejected`; VERI*FACTU lo scrive nel risultato. Dove lo stato non si può rileggere,
`fetch_status` risponde `unknown` e non chiama nessuno.

### Guasti del canale

Valgono per tutti i fornitori, ognuno nella sua forma.

| Scenario | Che cosa succede | L'invio solleva |
|---|---|---|
| `bad_credentials` | credenziali rifiutate a ogni chiamata | `CredentialsRejected` |
| `forbidden` | credenziali giuste, permesso mancante | `CredentialsRejected` |
| `expired_token` | un 401 prima del previsto | niente se il token si rinnova, altrimenti `CredentialsRejected` |
| `rate_limited:30` | un 429 con `Retry-After: 30` | `RateLimited`, con `retry_after` |
| `server_error` | un 503, niente è elaborato | `ProviderUnreachable` |
| `outage` | un 503 a ogni chiamata | `ProviderUnreachable` |
| `unreachable` | collegamento rifiutato: niente è partito | `ProviderUnreachable` |
| `timeout_before` | tempo scaduto, documento mai elaborato | `OutcomeUnknown` |
| `timeout_after` | documento elaborato, risposta persa | `OutcomeUnknown` |
| `gateway_timeout` | documento elaborato, il gateway risponde 504 | `OutcomeUnknown` |
| `unreadable` | documento elaborato, risposta illeggibile | `OutcomeUnknown` |

`server_error`, `outage` e `gateway_timeout` accettano un altro codice (`server_error:500`). Un 500
o un 502 non dicono se il documento è stato registrato, quindi l'errore è `OutcomeUnknown` anche
quando non lo è stato.

**Quante volte.** `bad_credentials`, `forbidden` e `outage` durano; gli altri accadono una volta, o
quelle scritte (`*3`, `*always`).

**Su quale chiamata.** `bad_credentials`, `outage` e `unreachable` colpiscono qualunque chiamata, gli
altri l'invio. Dopo la chiocciola se ne sceglie un'altra: `auth` (l'accesso), `send`, `status`,
`access` (la prova delle credenziali), `lookup` (la ricerca di un documento), `any`. Chi riceve ha
[le sue](#le-fatture-che-arrivano), e un fornitore può averne altre: le elenca il messaggio d'errore
quando il nome non esiste. KSeF e Fatture in Cloud
cominciano con una lettura, che l'adattatore ripete da solo: per fermarli serve `unreachable*always`.

**Dove le credenziali non sono una chiave.** SdICoop e VERI*FACTU presentano un certificato: se è
quello sbagliato il collegamento con SdI non si apre (`ProviderUnreachable`), e l'AEAT risponde
`CertificateRefused`. La PEC risponde coi codici di SMTP.

### Modificatori

| Scenario | Che cosa succede |
|---|---|
| `late_acceptance:3` | le prime tre letture dello stato non dicono ancora l'esito |
| `out_of_order` | le notifiche arrivano dalla più recente alla più vecchia |
| `repeated:2` | ogni notifica arriva due volte |

### Uno scenario per invio

Un elenco vale un invio alla volta; finito l'elenco la rete torna a decidere da sola.
`next_scenario` ne aggiunge altri.

```python
from einvoice.simulator import simulated_wire

wire = simulated_wire("aruba", scenario=["server_error", "delivered"])
transport = transport_for_provider("aruba", wire=wire)
wire.next_scenario("not_delivered", "timeout_after")
```

Il **filo** (`wire`) è il fornitore, con la sua memoria: due trasporti con lo stesso filo parlano
con lo stesso fornitore, un filo nuovo non ha ancora visto niente. Quello di un trasporto
costruito con `environment="simulator"` si prende con `simulator_of(transport)`.

`simulated_wire` accetta anche `credentials={"username": "prova", "password": "prova"}`, quando il
simulatore deve pretendere quelle e nessun'altra, e `provider_limits=True`, che applica i limiti di
frequenza documentati dal fornitore.

## Guardare che cosa è passato

```python
from einvoice.simulator import simulator_of

transport = transport_for_provider("aruba", environment="simulator")
result = asyncio.run(EInvoiceEngine(get_renderer("fatturapa"), transport).process(invoice))
wire = simulator_of(transport)
for exchange in wire.log:
    print(exchange)
# → #1 auth: POST /auth/signin → 200
# → #2 send: POST /services/invoice/upload → 200
print(sorted(wire.log.of("send")[0].request_json()))     # → ['dataFile']
print(len(wire.documents), wire.documents[0].rejected)   # → 1 False
```

Ogni scambio ha metodo, percorso, intestazioni, corpo e guasto messo in scena. `wire.documents`
sono i documenti che il fornitore ha ricevuto, compresi quelli scartati (`rejected`):
è il modo di provare che dopo un guasto la fattura partita è una sola.

## Riprodurre un difetto

Un tempo scaduto dopo la consegna, e il controllo che evita la seconda fattura:

```python
from einvoice import OutcomeUnknown

wire = simulated_wire("aruba", scenario="timeout_after", ids="segnalazione-17")
transport = transport_for_provider("aruba", wire=wire)
rendered = get_renderer("fatturapa", transmitter=transport.transmitter).render(invoice)
try:
    asyncio.run(transport.transmit(rendered, invoice))
except OutcomeUnknown as exc:
    recovery = asyncio.run(transport.recover(rendered, invoice, raw=exc.raw))
print(recovery.state, len(wire.documents))               # → received 1
saved = wire.log.save("prima.json")
```

`recover` trova il documento dove il fornitore permette di cercarlo; dagli altri risponde
`unknown`, in produzione come qui.

Il file salvato si può allegare a una segnalazione. Al posto di nomi, partite IVA, importi e
documenti c'è una descrizione (`«file: 4213 byte»`), e le credenziali non entrano nel registro
nemmeno in memoria. `save(…, personal_data=True)` tiene i dati, per chi ne ha bisogno e può
conservarli. Resta un caso da guardare a mano: una credenziale scritta dentro il percorso di un
indirizzo.

Per sapere che cosa cambia fra due versioni si confrontano due registri:

```python
from einvoice.simulator import compare_logs, load_log

for difference in compare_logs(load_log("prima.json"), wire.log):
    print(difference)
```

Orari, impronte e altri valori che cambiano a ogni esecuzione non contano. Di un testo sostituito
il file salvato dice solo la lunghezza: per vedere un valore che cambia a parità di lunghezza si
confrontano due registri in memoria.

## Il tempo e gli identificativi

Di norma l'esito c'è subito. Con `step` la rete ha i suoi passi: un numero di secondi, o
`"nominal"` per i tempi veri. Con `MockClock` il tempo lo fa passare chi prova.

```python
from datetime import UTC, datetime

from einvoice.mock import MockClock

wire = simulated_wire("aruba", scenario="delivered", step="nominal", ids="prova-1",
                      clock=MockClock(datetime.now(UTC)))
transport = transport_for_provider("aruba", wire=wire)
result = asyncio.run(EInvoiceEngine(get_renderer("fatturapa"), transport).process(invoice))
print(asyncio.run(transport.fetch_status(result.submission.provider_id)).status)     # → pending
wire.advance(days=2)
print(asyncio.run(transport.fetch_status(result.submission.provider_id)).status)     # → delivered
```

`ids` è il seme degli identificativi: a parità di seme e di orologio sono gli stessi. Le scadenze
dei token le guarda l'adattatore, con l'orologio della macchina.

**Un documento simulato si riconosce.** I risultati portano `environment="simulator"` e gli
identificativi hanno un segno dichiarato, che `is_simulated_id` riconosce:

```python
from einvoice.simulator import is_simulated_id

print(is_simulated_id(result.submission.provider_id))    # → True
```

Fa eccezione il numero di e-Factura (Romania): sono dieci cifre, e può coincidere con uno vero.
Arriva sempre insieme a un identificativo simulato.

## Le notifiche

`wire.webhooks()` restituisce le notifiche accadute, nella forma del fornitore e con la firma che
il preset dichiara. Il segreto è `simulator`, o quello in `credentials={"webhook_secret": …}`.

```python
from einvoice import verify_webhook

transport = transport_for_provider("b2brouter", environment="simulator", scenario="delivered")
result = asyncio.run(EInvoiceEngine(get_renderer("ubl"), transport).process(invoice))
for hook in simulator_of(transport).webhooks():
    verified = verify_webhook("b2brouter", body=hook.body, headers=hook.headers, secret="simulator")
    notification = transport.parse_notification(verified.json())
```

`hook.body` e `hook.headers` sono la richiesta HTTP come arriverebbe; `hook.payload` è ciò che si
passa a `parse_notification`. Chi firma con una chiave privata (`jwt-es256`) si verifica con
`webhook_public_key()`: una notifica simulata non passa mai con la chiave vera. L'elenco è vuoto
per i fornitori che non notificano, dove lo stato si chiede.

## Le fatture che arrivano

Anche un fornitore simulato riceve: una fattura d'esempio per ogni giorno lavorativo dell'ultima
settimana, nel formato della piattaforma. `wire.arrive` fa arrivare i file che si vogliono, e con
`samples=False` arrivano solo quelli.

```python
wire = simulated_wire("invoicetronic", samples=False)
transport = transport_for_provider("invoicetronic", wire=wire)
wire.arrive(rendered.content, filename="IT01234567897_00009.xml")

async def read(transport):
    return [document.filename async for document in transport.received(confirm=True)]

print(asyncio.run(read(transport)))                         # → ['IT01234567897_00009.xml']
print([arrival.confirmed for arrival in wire.arrivals])     # → [True]
```

- `wire.arrivals` dice di ogni documento se è stato confermato e che cosa gli si è risposto
  (`responses`). `wire.arrival_webhooks()` dà le notifiche di chi ne manda: `payload` va a
  `parse_received`.
- Le fatture d'esempio sono intestate all'azienda di chi prova quando si passa la sua partita IVA in
  `company_id`, al trasporto con `environment="simulator"` o a `simulated_wire`.
- Una fattura d'esempio porta il giorno nell'identificativo (`SIM-IN-20261224`), quindi un altro processo
  la ritrova uguale. Dove i documenti ricevuti hanno un nome loro, come in Aruba, si usa quello.
- I guasti si mettono anche qui, dopo la chiocciola: `inbox` è l'elenco, `file` lo scarico, poi
  `confirm`, `evidence` e `respond`. Con `rate_limited:30@file` il limite arriva a chi scarica.

Come si leggono, si conservano e si risponde lo dice [RECEIVING.md](RECEIVING.md).

## La PEC

`smtplib` e `imaplib` sono quelli veri, davanti a una casella in memoria. Dopo un invio ci sono
l'accettazione e l'avvenuta consegna del gestore, poi le ricevute di SdI nella loro busta.

```python
transport = transport_for_provider("sdi_pec", environment="simulator", scenario="not_delivered")
result = asyncio.run(EInvoiceEngine(get_renderer("fatturapa"), transport).process(invoice))
print(asyncio.run(transport.fetch_status(result.submission.provider_id)).sdi_status)     # → MC
simulator_of(transport).mailbox.deliver_invoice(rendered.content, "IT01234567897_00009.xml")
```

`deliver_invoice` fa arrivare una fattura di un fornitore, col suo file di metadati.
`unreachable@accept` e `unreachable@deliver` sono gli avvisi di non accettazione e di mancata
consegna del gestore. Dalla casella simulata si scrive solo a SdI, e l'indirizzo da cui
rispondono le sue ricevute non esiste.

## Da altri linguaggi

Il simulatore è anche un servizio HTTP locale, scritto con la sola libreria standard:

```bash
einvoice simulator --provider aruba --port 8080 --scenario timeout_after --scenario auto
```

Al programma si dà `http://127.0.0.1:8080` al posto dell'indirizzo del fornitore: i percorsi sono
gli stessi, anche dove l'accesso e l'invio hanno due host diversi. In Python è
`transport_for_provider("aruba", environment="simulator", sandbox_base_url="http://127.0.0.1:8080")`.

I comandi stanno sotto `/_simulator`:

| Chiamata | A che cosa serve |
|---|---|
| `GET /_simulator/` | fornitore, scenario, operazioni |
| `GET /_simulator/documents` | i documenti ricevuti, coi passi accaduti |
| `GET /_simulator/log` | il registro senza dati personali; `?personal_data=true` li tiene |
| `GET /_simulator/webhooks` | le notifiche accadute; `?id=…` per un documento solo |
| `POST /_simulator/webhooks` | le consegna a `{"url": "http://127.0.0.1:3000/notifiche"}` |
| `POST /_simulator/scenario` | gli scenari dei prossimi invii: `{"scenarios": ["rejected:00404"]}` |
| `POST /_simulator/advance` | fa passare il tempo: `{"seconds": 3600}` |
| `POST /_simulator/reset` | dimentica tutto |

```bash
curl -s http://127.0.0.1:8080/_simulator/log
curl -s http://127.0.0.1:8080/_simulator/scenario -H 'Content-Type: application/json' \
     -d '{"scenarios": ["rate_limited:30", "delivered"]}'
```

- Ascolta su `127.0.0.1`. Un altro indirizzo si accetta solo con `--allow-remote`: il registro
  contiene fatture. Le notifiche si consegnano solo sulla stessa macchina.
- Ogni risposta porta l'intestazione `X-Simulated`.
- Un tempo scaduto è una connessione chiusa senza risposta, dopo `--hang` secondi. `unreachable` è
  una connessione interrotta: per un collegamento rifiutato si spegne il servizio.
- `--credential NOME=VALORE` fa pretendere una credenziale. È visibile a chi guarda i processi:
  mai una vera.
- `--log FILE` salva il registro alla chiusura; `--seed TESTO` rende ripetibili gli identificativi.
- La PEC non passa da HTTP, e i canali a mano non hanno un indirizzo: ci sono solo in Python.

Da una prova in Python, su una porta libera:

```python
from einvoice.simulator.server import SimulatorServer

with SimulatorServer("aruba", scenario="delivered") as server:
    transport = transport_for_provider("aruba", environment="simulator", sandbox_base_url=server.url)
    result = asyncio.run(EInvoiceEngine(get_renderer("fatturapa"), transport).process(invoice))
    print(len(server.wire.documents))                    # → 1
```

## Quali fornitori, e da dove viene la forma

Ci sono tutti; `einvoice simulator --list` li elenca. Dove il file lo consegna una persona (`file`)
non ci sono richieste né guasti del canale: il simulatore fa la consegna al suo posto, e il documento
ha il suo esito e le sue ricevute.

```python
transport = transport_for_provider("agenzia_entrate", environment="simulator", scenario="not_delivered")
result = asyncio.run(transport.transmit(rendered, invoice))
print(asyncio.run(transport.fetch_status(result.provider_id)).sdi_status)       # → MC
print([receipt.name for receipt in simulator_of(transport).receipts(result.provider_id)])
```

| Forma | Che cosa fa | Da dove viene |
|---|---|---|
| `aruba` | accesso, rinnovo, invio, stato, callback, codici dei controlli immediati, fatture ricevute, notifiche di SdI, esito committente | [documentazione di Aruba](https://fatturazioneelettronica.aruba.it/apidoc/docs.html) 1.25.0 |
| `fattureincloud` | aliquote, documento, XML scritto dal servizio, invio, stato, evento, documenti ricevuti e i loro file | [OpenAPI di Fatture in Cloud](https://github.com/fattureincloud/openapi-fattureincloud) 2.1.8 |
| `ksef` | sfida, token, sessione, fattura decifrata davvero, stato, UPO | [OpenAPI e guide del Ministero](https://github.com/CIRFMF/ksef-docs) 2.11 |
| `sdicoop` | SOAP con MTOM, risposta immediata, ricevute come chiamate di SdI | WSDL e XSD di [fatturapa.gov.it](https://www.fatturapa.gov.it/) |
| `verifactu` | SOAP, un esito per registro, attesa fra gli invii, codici dell'AEAT | XSD e [descrizione del servizio](https://www.agenciatributaria.es/AEAT.desarrolladores/Desarrolladores/_menu_/Documentacion/Sistemas_Informaticos_de_Facturacion_y_Sistemas_VERI_FACTU/Sistemas_Informaticos_de_Facturacion_y_Sistemas_VERI_FACTU.html) 1.0.3 |
| `pec` | SMTP, IMAP, ricevute del gestore, ricevute di SdI | [RFC 6109](https://www.rfc-editor.org/rfc/rfc6109) e schemi di SdI |
| `hub` | la piattaforma descritta dal suo preset: percorsi, campi, accesso, firma, parole dello stato | il preset, con le fonti che dichiara ([PROVIDERS.md](PROVIDERS.md)) |
| `peppol`, `zucchetti` | il gateway di un access point, il Digital Hub | **nostra**: il contratto lo dà chi vende il servizio |
| `file` | la consegna a mano, con le regole e le ricevute della rete | nessun collegamento da imitare: il percorso è quello di [MOCK.md](MOCK.md) |

Le pagine sono state lette il 2026-12-26. Dove una fonte tace la scelta è nostra, ed è scritta
nella docstring del servizio in `src/einvoice/simulator/services/`.

Dalle prove in Python SdICoop e VERI*FACTU rispondono dentro il processo. Dagli altri linguaggi il
servizio locale li serve in HTTP semplice, senza la mutua autenticazione.

## Che cosa non dimostra

Il simulatore prova **il codice**. Solo la sandbox del fornitore prova **il collegamento**.

- **Account, certificati, permessi, abilitazioni.** Qui una credenziale qualunque va bene.
- **Che il preset dica il vero.** Il simulatore di un hub risponde dove il preset dice di bussare:
  se un percorso è sbagliato, qui funziona e in produzione no. `endpoints_verified` dice quali
  preset seguono un contratto pubblico intero, `docs_url` dove si legge.
- **I fornitori che il pacchetto non sa ancora parlare** (`missing_adapter` nel preset). Il
  simulatore risponde nella forma generica dell'hub, utile a provare stati ed errori; con la sandbox
  e in produzione il trasporto si ferma e dice che cosa manca. `--list` li segna.
- **I controlli che il fornitore non pubblica**, e la validazione completa di uno schema: l'XSD di
  FA(3) e gli Schematron europei non ci sono.
- **I tempi.** Le risposte sono immediate, e i limiti di frequenza si applicano solo a richiesta.

Prima di andare in produzione serve almeno un invio nell'ambiente di prova del fornitore, dove c'è.
