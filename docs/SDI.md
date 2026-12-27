# Collegarsi a SdI

Due canali arrivano al Sistema di Interscambio senza intermediari: la **PEC**, gratuita e aperta a
tutti, e **SdICoop**, il servizio web per i canali accreditati. Questa pagina dice come si usano, che
cosa fanno quando qualcosa va male e dove si provano. Per gli intermediari (Aruba, Fatture in Cloud, gli
hub) c'è [TRANSPORT.md](TRANSPORT.md).

Le regole vengono dalle *Specifiche tecniche relative al Sistema di Interscambio* 1.8.4 e dalle
*Istruzioni per il servizio SDICoop* 3.3, pubblicate su
https://www.fatturapa.gov.it/it/norme-e-regole/DocumentazioneSDI/. Dall'11/01/2027 vale la 1.8.5, con
l'Elenco dei controlli 2.1: per la PEC (§3.1.1) non cambia niente. Pagine lette il 26/12/2026;
istruzioni, WSDL e XSD di SdICoop l'08/12/2026.

## Con la PEC

```python
from einvoice import transport_for_provider

transport = transport_for_provider(
    "sdi_pec", environment="production",
    username="fatture@pec.trattoria.example", password="…",
    smtp_host="smtps.pec.gestore.example", imap_host="imaps.pec.gestore.example",
    extra={"sdi_address": saved_address},      # None finché SdI non ne ha assegnato uno
)
result = await transport.transmit(rendered, invoice)            # provider_id = il nome del file
status = await transport.fetch_status(result.provider_id)
```

`environment="production"` va scritto: la PEC non ha un ambiente di prova e ogni messaggio a SdI è vero.
Per provare c'è `environment="simulator"`, con una casella in memoria
([SIMULATOR.md](SIMULATOR.md#la-pec)).

La fattura parte dalla casella del cliente con `smtplib` e le ricevute si leggono dalla stessa casella
con `imaplib`. Le regole di SdI si controllano prima di aprire la connessione:

| Regola | Che cosa fa il trasporto |
|---|---|
| Il primo invio va a `sdi01@pec.fatturapa.it`. Con la prima risposta SdI assegna l'indirizzo per i successivi, e un altro «non garantisce il buon fine» | `read_mailbox()` lo restituisce in `assigned_address`: si salva e si passa in `extra["sdi_address"]`. Un indirizzo fuori da `pec.fatturapa.it` è rifiutato |
| Un messaggio pesa al massimo 30 MB con gli allegati, e può portare più file | `send_files([…])` per più file. Oltre i 30 MB, `ValidationError` |
| Il nome del file è `IT`, l'identificativo, `_`, un progressivo fino a 5 caratteri e `.xml`, `.xml.p7m` o `.zip` (§2.2) | Un nome sbagliato non parte: SdI lo scarterebbe con 00001 |

Il preset `sdipec` è per chi spedisce a mano: non chiede credenziali e scrive il file.

### Leggere la casella

```python
from einvoice import parse_invoice

read = await transport.read_mailbox(after_uid=last_uid)         # non segna e non sposta niente
for found in read.receipts:                                     # RC, NS, MC, NE, DT, AT
    find_lifecycle(found.receipt.filename).apply(found.to_notification())
for received in read.invoices:                                  # il .p7m è già aperto
    store(parse_invoice(received.content), received.sdi_id)
save(read.last_uid, read.assigned_address)
```

| Campo | Che cosa contiene |
|---|---|
| `receipts` | le ricevute di SdI |
| `invoices` | le fatture ricevute, col file dei metadati (`MT`) |
| `certifications` | le ricevute del gestore PEC: parlano del messaggio, non della fattura |
| `assigned_address` | l'indirizzo di SdI da usare |
| `last_uid` | da passare la volta dopo. Si ferma prima di un messaggio che il server non ha dato, così si rilegge |
| `problems` | ciò che non si è letto, col motivo, anche un messaggio scritto male. Non ferma il resto |

Il gestore PEC riconfeziona ogni messaggio: la busta dice «Per conto di: sdiNN@pec.fatturapa.it» e quello di SdI
viaggia allegato, come `postacert.eml`. Il lettore guarda in tutti e due gli strati, e legge le ricevute con
`parse_sdi_receipt`, come ogni altro canale.

**Conta solo ciò che arriva da SdI.** Chiunque può scrivere a una casella PEC, e un allegato chiamato `IT…_RC_001.xml`
non è per questo una ricevuta: una consegna falsa chiuderebbe una fattura scartata, uno scarto falso la farebbe emettere
due volte, una fattura falsa entrerebbe negli acquisti. Ricevute e fatture si leggono solo dai messaggi di
`pec.fatturapa.it`; gli altri finiscono in `problems`, col motivo. Il trasporto si fida del mittente scritto nel messaggio:
la PEC lo garantisce, la posta ordinaria no. Se il gestore lo permette, la casella si chiude alla posta ordinaria.

`fetch_status(nome_del_file)` guarda gli ultimi 30 giorni (`extra["lookback_days"]`) e risponde con la
ricevuta **più avanzata**. Arrivano fuori ordine: una RC letta dopo una DT non riporta indietro la fattura.

**Un nome di file è di un documento solo.** SdI scarta con 00002 un nome già usato, e
`raw["repeated_name"]` dice di chi era:

| Valore | Significa |
|---|---|
| `same` | lo stesso file mandato due volte: vale il primo |
| `other` | un'altra fattura, che SdI non ha preso. Si rimanda con un progressivo nuovo |
| `unknown` | le ricevute non lo dicono. Quelle verso la pubblica amministrazione non portano l'impronta del file |

Se le ricevute stanno in una cartella loro, si passa in `extra["mailbox"]` col nome che mostra il programma
di posta (`Ricevute SdI`).

### Quando l'invio va male

| Che cosa succede | Errore | Che cosa fare |
|---|---|---|
| Le credenziali sono rifiutate | `CredentialsRejected` | Correggerle. Niente è partito |
| Il server non risponde, o cade prima del contenuto | `ProviderUnreachable` | Riprovare più tardi. Niente è partito |
| Il server rifiuta il messaggio | `DocumentRejected` | Il codice SMTP è in `exc.code`. Niente è partito |
| La risposta dopo il contenuto non arriva | `OutcomeUnknown` | `recover`, che cerca le ricevute nella casella |

Rimandare lo stesso file, con lo stesso nome, non crea una seconda fattura. Rimandarla con un nome nuovo
sì.

**Hosting che bloccano la posta in uscita.** Alcune piattaforme chiudono le porte SMTP (25, 465, 587) sui
piani d'ingresso: Railway lo fa su Free, Trial e Hobby. Il collegamento non viene rifiutato: resta muto fino allo scadere dell'attesa. Il
messaggio d'errore lo dice, e la guida di configurazione lo ripete (`step.smtp_may_be_blocked`).

La connessione è sempre cifrata (TLS dal primo byte, o STARTTLS), con certificato e nome verificati. Una
password con lettere accentate va bene se il server ammette `AUTH PLAIN`; altrimenti l'errore lo dice.

## Con SdICoop

SdICoop è SOAP su HTTPS con autenticazione a certificato. Si apre ai canali accreditati sul Sistema di
Accreditamento (https://accreditamento.fatturapa.gov.it/): accordo di servizio, certificati, test di
interoperabilità, produzione. È la strada di un intermediario. Il pacchetto la segue sui WSDL e gli XSD
ufficiali, conservati con le loro impronte in `tests/schemas/sdicoop`. Il preset `sdicoop` porta la guida in 31 lingue e i
campi del certificato client; gli indirizzi arrivano con l'accordo.

```python
from einvoice import transport_for_provider

transport = transport_for_provider(
    "sdicoop", environment="sandbox",
    sandbox_base_url="https://…/ricevi_file",             # SdIRiceviFile di prova
    client_cert="sdi-client.pem", client_key="sdi-client.key",
    extra={"ca_file": "ca-sdi.pem",                       # chi firma il certificato dei server di SdI
           "notifica_url": "https://…/ricevi_notifica"},  # SdIRiceviNotifica, sullo stesso host
)
result = await transport.transmit(rendered, invoice)      # sdi_id = IdentificativoSdI
```

In produzione l'indirizzo è `base_url`. Se `notifica_url` è su un altro host, `"environment": "test"` in
`extra`, con l'indirizzo di prova in `base_url`, dichiara di prova tutti e due.

- **Mandare un file** (`transmit`): uno per chiamata, al massimo 5 MB, in MTOM (`"mtom": False` in `extra`
  per il base64 nel messaggio). Un `Errore` nella risposta vuol dire che SdI non ha preso il file, ed è
  un'eccezione con il codice in `exc.code`:

  | `exc.code` | Significa | Eccezione | Che cosa fare |
  |---|---|---|---|
  | `EI01` | file vuoto | `DocumentRejected` | correggere il file |
  | `EI02` | servizio non disponibile | `ProviderUnreachable` | rimandare più tardi (`exc.retryable`) |
  | `EI03` | utente non abilitato | `CredentialsRejected` | rivedere l'accreditamento del canale |
  | `EI04` | tipo di file non corretto | `DocumentRejected` | correggere il file |

  Una risposta che non arriva o non si legge è `OutcomeUnknown`: il file può essere a SdI.
- **Rispondere a una fattura ricevuta dalla pubblica amministrazione** (`send_customer_outcome`): manda
  l'esito del committente (`EC`). `ES00` porta il motivo dello scarto, già letto.
- **Lo stato non si chiede**: SdI chiama un servizio *tuo*, e `fetch_status` lo dice.

### I tuoi endpoint

SdI chiama TrasmissioneFatture con le ricevute di ciò che hai mandato e RicezioneFatture con le fatture
che ricevi. Il pacchetto legge la richiesta e scrive la risposta; il server web è il tuo.

```python
from einvoice import SdiCoopFault, parse_sdicoop_request, sdicoop_fault, sdicoop_response

try:
    message = parse_sdicoop_request(body, request.headers["content-type"])
except SdiCoopFault as exc:
    status, headers, answer = sdicoop_fault(str(exc))           # SdI riproverà
else:
    if message.operation == "RiceviFatture":
        store(message.invoice_xml, message.receipt)             # .p7m aperto, MT letto
    elif message.receipt:
        find_lifecycle(message.receipt.filename).apply(message.to_notification())
    status, headers, answer = sdicoop_response(message)         # ER01, oppure 202 vuoto
```

- **Chi chiama lo controlla il server web**: l'endpoint si apre solo in TLS a mutua autenticazione, col
  certificato client di SdI che arriva con l'accordo. `parse_sdicoop_request` non sa chi ha mandato il
  messaggio.
- `RiceviFatture` vuole la risposta `ER01`: si dà quando la fattura è conservata. Le altre operazioni si
  chiudono con un `202` senza corpo.
- Una ricevuta illeggibile in una chiamata ben formata non solleva, altrimenti SdI la ripeterebbe. Il
  motivo è in `message.problem`.

Non sono verificati gli indirizzi veri, i certificati e il comportamento dei server di SdI: senza
accreditamento non si può. Gli indirizzi nei WSDL sono quelli di produzione e in `http://`, mentre la
specifica impone HTTPS: il pacchetto non li usa. I certificati client di SdI pubblicati sul sito (`sdi_client_test.cer_`,
`sdi_client_prod.cer_`) sono scaduti nel 2020 e nel 2018: quelli in uso li dà il Sistema di Accreditamento. SDIFTP non è
implementato.

## Ambienti di prova

| Canale | Prova | Fonte, letta il 26/12/2026 |
|---|---|---|
| PEC | Non c'è: ogni messaggio è una trasmissione vera | Specifiche SdI §3.1.1 |
| Caricamento su Fatture e Corrispettivi | Non c'è: ogni file caricato è vero | Specifiche SdI §3.1.5 |
| SdICoop | Per i canali accreditati, all'indirizzo che danno loro. I file sono «privi di valore legale», i test «non riguardano il contenuto dei file», e c'è un tetto giornaliero di invii | [Sperimentazione](https://www.fatturapa.gov.it/it/sistemainterscambio/sperimentazione/) |

Senza accreditamento restano due strade, e nessuna esce dalla macchina: il **simulatore** risponde al
posto di SdI con le chiamate vere ([SIMULATOR.md](SIMULATOR.md)), il **mock** applica al documento i
controlli di SdI ([MOCK.md](MOCK.md)).

Quali intermediari hanno un ambiente di prova, con la pagina e la data, è in
[PROVIDERS.md](PROVIDERS.md#come-si-leggono-le-tabelle). Che cosa succede in ognuno è in
[ENVIRONMENTS.md](ENVIRONMENTS.md#che-cosa-succede-in-prova).

Due che non hanno una scheda, letti l'8 dicembre 2026:

| Chi | Prova | Fonte |
|---|---|---|
| A-Cube | si accede con `environment=sandbox`: «no documents reach tax authorities». L'indirizzo italiano non è pubblicato | [authentication](https://docs.acubeapi.com/documentation/common/authentication) |
| La rete Peppol | per i Service Provider: membri OpenPeppol con un certificato di prova, e il Testbed per ottenere quello di produzione | [join](https://peppol.org/join/), [testbed](https://peppol.org/tools-support/testbed/) |

## File firmati

Un `.p7m` ricevuto si apre da solo, dalla PEC e da SdICoop. `extract_p7m` e `unwrap_signed_file` fanno lo
stesso con un file qualunque (DER, BER, base64, firme annidate). La firma **non** si verifica:
[SIGNING.md](SIGNING.md).
