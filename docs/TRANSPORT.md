# Transport (canali)

Un transport consegna un `RenderedDocument` su un canale e normalizza gli esiti.

```python
from einvoice.transport import get_transport, TransportConfig, available_transports
available_transports()   # ['aruba','fattureincloud','file','hub','infocert','notartel',
                         #  'peppol','sdi','wolters_kluwer','xml_export','zucchetti', ...]
t = get_transport("aruba", TransportConfig(name="aruba", username=..., password=..., sandbox=True))
res = await t.transmit(rendered, invoice)       # SubmissionResult
st  = await t.fetch_status(res.provider_id)     # TransportStatus
```

Interfaccia:

```python
class Transport(ABC):
    name: str
    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult: ...
    async def fetch_status(self, provider_id: str) -> TransportStatus: ...
    def parse_notification(self, payload: dict) -> Notification | None: ...   # webhook → esito
```

## Canali inclusi

| Canale | Config richiesta | Note |
|---|---|---|
| `file` (`file_export`) | — | scrive in `extra['output_dir']`; ritorna i byte. Zero rete. |
| `fattureincloud` | `api_key`, `company_id` | API strutturata: mappa l'`Invoice` (ignora il rendered). |
| `aruba` | `username`, `password` | upload XML base64 (`uploadSigned` per i file già firmati); `sandbox=True` host Demo con simulatore SdI. |
| `zucchetti` | `api_key`, `base_url` | upload XML base64 sul Digital Hub. |
| `peppol` | `base_url`, `api_key` | **Access Point** gateway: invia **UBL** (non FatturaPA). |
| `sdi` | (= fattureincloud) | alias del canale SdI di default; sovrascrivibile. |
| `fattureincloud_xml` | `api_key`, `company_id` | Come sopra ma **carica la FatturaPA già renderizzata** invece di farla ri-derivare a FIC: da preferire quando l'XML è il documento di riferimento. |
| `hub` · `infocert` · `notartel` · `wolters_kluwer` | `base_url` + `api_key` **o** `username`+`password` | Hub REST **configurabile** — vedi sotto. |
| `pec` (`sdi_pec`) | `username`, `password` della casella PEC + `extra` `smtp_host`, `imap_host` | **SdI diretto, gratuito**: invio con `smtplib`, ricevute e fatture ricevute lette con `imaplib`. Vedi [SDI.md](SDI.md). |
| `sdicoop` | `base_url` dell'accordo + `extra` `client_cert`, `client_key` | **SdI diretto per canali accreditati**: SOAP/MTOM su TLS a mutua autenticazione; più i gestori dei tuoi endpoint. Vedi [SDI.md](SDI.md). |
| `mock` (`sandbox`) | — | **Ambiente di prova**: applica le regole del paese, segue il percorso della sua rete, restituisce le ricevute. Zero rete, zero dipendenze — vedi [MOCK.md](MOCK.md). |

Per le **piattaforme con preset pronto** (Fiscozen, Storecove, Chorus Pro, …)
vedi [PROVIDERS.md](PROVIDERS.md): `transport_for_provider("fiscozen", …)`
costruisce il trasporto giusto con le credenziali giuste.

`extra` porta override specifici (es. `auth_url`, `sender_id`, `receiver_scheme`).

## Hub configurabile (`GenericHubTransport`)

L'Italia ha una coda lunga di intermediari SdI — InfoCert Legalinvoice HUB,
Notartel, Wolters Kluwer Fattura SMART, più ogni software house regionale — e
hanno tutti la stessa forma: autenticarsi con un token, fare POST dell'XML in
base64 sotto *qualche* nome di campo, interrogare un endpoint documento per
l'esito SdI. Cambiano solo i **nomi**.

Scrivere un modulo per fornitore significa pubblicare codice contro contratti
che non possiamo testare né tenere allineati al ciclo di rilascio di ciascun
vendor. Questo transport prende quei nomi da `extra`, così **integrarne uno è
configurazione, non un rilascio**:

```python
get_transport("infocert", TransportConfig(
    name="infocert",
    base_url="https://hub.legalinvoice.it/api/v1",
    api_key="…",
    extra={"upload_path": "/documents", "content_field": "fileContent"},
))
```

| chiave di `extra` | default | significato |
|---|---|---|
| `upload_path` | `/invoices` | path in POST, appeso a `base_url` |
| `status_path` | `/invoices/{id}` | path di stato; `{id}` viene sostituito |
| `content_field` | `content` | campo che porta l'XML base64 |
| `filename_field` | `filename` | campo che porta il nome file |
| `auth_scheme` | `bearer` | `bearer` \| `apikey` \| `basic` |
| `auth_header` | `X-API-Key` | header usato quando lo schema è `apikey` |
| `extra_fields` | `{}` | unito al body di upload così com'è |
| `body_format` | `json` | `json` (base64 in un campo) oppure `xml` (il file così com'è, `application/xml`) |
| `status_field` | — | campo dello stato, letto prima dei nomi soliti (`marking` per Openapi) |

Costruito con il nome di un preset (`TransportConfig(name="openapi_it", …)`,
come fanno i prodotti) e **senza** `base_url`, l'hub prende l'indirizzo del
preset — quello di prova se `sandbox` è acceso e il preset ne documenta uno — e
insieme i nomi dei campi del preset. Con un `base_url` scritto dal chiamante
resta l'hub con i suoi valori di serie, come prima. `transport.environment`
dice `sandbox`, `production` o `unknown` (un host che il preset non conosce).

Ogni chiave ha un default che segue la convenzione più diffusa: un hub che la
rispetta ha bisogno solo di `base_url` e di una credenziale.

La mappa degli stati accetta vocabolario **italiano, inglese e codici SdI grezzi**
(`consegnato` / `delivered` / `RC` → `accepted`), e la dicitura originale del
fornitore resta in `sdi_status` per il supporto.

Scrivere un adapter dedicato ha senso solo quando il flusso è davvero diverso
(autenticazione multi-step, API a documento strutturato invece che upload XML).

## Quando la rete si comporta male

Le regole stanno in `transport/_http.py`, così nessun trasporto deve
ricordarsele:

- **Una scrittura non si ripete mai da sola.** Si ritentano solo `GET` e `HEAD`
  (errori di rete, `429`, `502`, `503`, `504`, con una pausa breve). Un `POST`
  che carica una fattura e perde la risposta può essere stato accettato:
  rimandarlo è come una vendita diventa due fatture.
- **«Non partito» e «forse partito» sono due errori diversi.** Una connessione
  rifiutata è `ProviderError(status="error")`: si può ritentare. Una risposta
  persa dopo l'invio è `status="unknown"`: prima si controlla lo stato, poi si
  decide. Lo stesso vale per PEC e SdICoop.
- **I segreti non escono negli errori.** Il valore di `Authorization`, delle
  intestazioni con chiavi e dei campi password/token della richiesta è
  mascherato nel messaggio e in `raw`: quegli oggetti finiscono nei log e nelle
  risposte dei prodotti.
- **I reindirizzamenti non si seguono.** Un `302` verso un altro host porterebbe
  lì le credenziali.
- **Ogni chiamata ha un timeout**: `config.timeout`.

Il doppione lo riconosce SdI: un nome file già usato è scartato con `00002`, una
fattura già ricevuta (stesso cedente, tipo, anno, numero) con `00404`. Per questo
un nuovo tentativo dopo un esito sconosciuto va fatto, se va fatto, con lo
**stesso** nome file.

## Stati normalizzati

`exported · submitted · pending · delivered · accepted · rejected · not_delivered · error · unknown`
(i codici nativi restano in `raw` / `sdi_status`).

## Notifiche (esiti) → macchina a stati

I provider mandano notifiche asincrone (webhook/polling). `parse_notification`
le normalizza in `Notification`; applicarle avanza il `Lifecycle`:

```python
notif = transport.parse_notification(webhook_payload)   # es. Aruba "CONS" → DELIVERED
if notif:
    lifecycle.apply(notif)        # state → delivered, evento in audit_trail()
```

Tipi normalizzati: `DELIVERED` (RC), `REJECTED` (NS), `NOT_DELIVERED` (MC),
`OUTCOME`/`CUSTOMER_OUTCOME` (NE/EC), `DEADLINE_PASSED` (DT), `RECEIPT`.

## Firma e conservazione (pluggable)

```python
class Signer(Protocol):
    def sign(self, content: bytes, *, filename: str) -> tuple[bytes, str]: ...   # → CAdES .p7m

class ArchiveStore(Protocol):
    async def store(self, rendered, invoice, *, result=None) -> str: ...         # conservazione/audit
```

Passali all'`EInvoiceEngine`; `FileArchive("/dir")` è un default per dev/audit
(NON conservazione a norma certificata). La firma reale richiede certificato
qualificato (HSM/smart card/servizio) — oppure la delega al portale.

## Aggiungere un canale

```python
from einvoice.transport import Transport, TransportConfig, SubmissionResult, TransportStatus, register_transport
from einvoice.transport._http import request_json

class MyApTransport(Transport):
    name = "myap"
    async def transmit(self, rendered, invoice):
        resp = await request_json("POST", f"{self.config.base_url}/send",
                                  headers={"Authorization": f"Bearer {self.config.api_key}"},
                                  json={"xml": rendered.content.decode()})
        return SubmissionResult(transport=self.name, status="submitted", provider_id=str(resp.get("id")), raw=resp)
    async def fetch_status(self, provider_id):
        ...

register_transport("myap", MyApTransport)
```

## ⚠️ Endpoint reali

`file`, `fattureincloud` e `aruba` seguono API documentate (Aruba riletta
sulla documentazione pubblicata l'08/12/2026: vedi [SDI.md](SDI.md));
**Zucchetti/PEPPOL** hanno la struttura corretta (auth → upload base64 → stato)
ma i path esatti vanno confermati sul contratto API del tuo account.

`sandbox=True` porta a un ambiente di prova **solo** dove il fornitore ne
pubblica uno (`preset.sandbox_switches_host`); altrove gli invii sono veri.
Quali fornitori hanno un ambiente di prova, come ci si entra e cosa non fa:
[SDI.md](SDI.md#ambienti-di-prova). Per provare senza nessun fornitore c'è il
`mock` ([MOCK.md](MOCK.md)).
