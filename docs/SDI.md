# Collegarsi a SdI, e provarlo prima

Fino alla 0.11 il pacchetto parlava con il Sistema di Interscambio solo
attraverso un intermediario (Aruba, Fatture in Cloud, gli hub REST). I due
canali che non ne hanno bisogno — la **PEC**, gratuita e senza accreditamento, e
**SdICoop**, il servizio web per chi è accreditato — erano nominati e non
implementati. Questa pagina dice come si usano adesso, cosa fanno quando la rete
si comporta male, e dove si può provare senza mandare fatture vere.

Le regole vengono dalle *Specifiche tecniche relative al Sistema di
Interscambio* versione 1.8.4 (in vigore dal 15/05/2026) e dalle *Istruzioni per
il servizio SDICoop* 3.3, scaricate l'08/12/2026 da
https://www.fatturapa.gov.it/it/norme-e-regole/DocumentazioneSDI/. La 1.8.5
entra in vigore l'11/01/2027 insieme all'Elenco controlli 2.1.

---

## SdI via PEC, automatica

```python
from einvoice import transport_for_provider

t = transport_for_provider(
    "sdi_pec",
    username="fatture@pec.trattoria.it", password="…",
    smtp_host="smtps.pec.gestore.example", imap_host="imaps.pec.gestore.example",
    extra={"sdi_address": salvato or None},     # l'indirizzo assegnato, se lo conosci
)
risultato = await t.transmit(rendered, invoice)   # provider_id = nome del file
```

La fattura parte dalla casella PEC del cliente con `smtplib` e le ricevute si
leggono dalla stessa casella con `imaplib`: libreria standard, nessuna
dipendenza. Le regole del canale (§3.1.1) sono applicate **prima** di aprire la
connessione:

| Regola di SdI | Cosa fa il trasporto |
|---|---|
| Il primo invio va a `sdi01@pec.fatturapa.it`; SdI comunica col primo messaggio di risposta l'indirizzo da usare in seguito, e uno diverso «non garantisce il buon fine» | `read_mailbox()` restituisce `assigned_address`: lo salvi e lo passi come `extra["sdi_address"]`. Un indirizzo fuori da `pec.fatturapa.it` è rifiutato in configurazione |
| Messaggio con allegati entro 30 MB, più file per messaggio ammessi | `send_files([...])` per più file; oltre 30 MB (contati in byte decimali sul messaggio codificato) `ValidationError` |
| Nome file `IT` + identificativo + `_` + progressivo di massimo 5 caratteri + `.xml` / `.xml.p7m` / `.zip` (§2.2) | Controllato: un nome sbagliato non parte (SdI scarterebbe con 00001) |

### Leggere la casella

```python
lettura = await t.read_mailbox(after_uid=ultimo_uid)    # sola lettura: niente viene segnato o spostato
for r in lettura.receipts:
    lifecycle.apply(r.to_notification())                 # RC, NS con i codici, MC, NE, DT, AT
for f in lettura.invoices:
    parse_invoice(f.content)                             # il .p7m è già aperto
salva(lettura.last_uid, lettura.assigned_address)
```

Il gestore PEC riconfeziona il messaggio — la busta dice «Per conto di:
sdiNN@pec.fatturapa.it» e il messaggio di SdI viaggia allegato come
`postacert.eml` — e il lettore guarda dentro entrambi gli strati. Le ricevute
sono lette con `parse_sdi_receipt`, le stesse che ogni altro canale produce;
una fattura ricevuta porta con sé il file dei metadati (`MT`). Un allegato
illeggibile finisce in `problems` e non ferma la lettura delle altre ricevute.

**Conta solo ciò che arriva da SdI.** Chiunque può scrivere a una casella PEC, e
un allegato chiamato `IT…_RC_001.xml` non è per questo una ricevuta: una
«consegnata» falsa chiuderebbe una fattura scartata, uno «scarto» falso la
farebbe emettere due volte, una fattura falsa entrerebbe negli acquisti. Ricevute
e fatture si leggono quindi solo dai messaggi che vengono da un indirizzo di
`pec.fatturapa.it` (in uno dei due strati); gli altri finiscono in `problems` con
il motivo. Resta un limite: un messaggio di posta ordinaria che *dichiara* un
mittente di SdI, se il gestore PEC lo accetta come anomalia, passa lo stesso; la
garanzia del mittente la dà la PEC, e conviene tenere la casella chiusa alla
posta ordinaria quando il gestore lo permette.

`fetch_status(nome_file)` legge le ricevute degli ultimi 30 giorni
(`extra["lookback_days"]`) e risponde con la **più avanzata**, non con l'ultima
letta: le ricevute arrivano fuori ordine, e una RC letta dopo la DT non deve
riportare indietro una fattura già accettata.

### Quando l'invio va male

Il trasporto distingue tre casi, perché la risposta giusta è diversa:

| Cosa succede | `ProviderError.status` | Cosa fare |
|---|---|---|
| Connessione rifiutata, credenziali sbagliate, destinatario rifiutato, messaggio rifiutato dal gestore | `error` | Niente è partito: si può ritentare |
| Connessione persa **dopo** aver consegnato il contenuto | `unknown` | SdI potrebbe averlo: controllare la casella prima di ritrasmettere, e ritrasmettere solo con lo **stesso nome file**, che SdI scarta come duplicato (00002) |
| Il server non risponde nemmeno al collegamento | `error`, con il messaggio sull'hosting | Vedi sotto |

Il trasporto non ritenta mai un invio da solo. Un invio ripetuto con un nome
nuovo è una seconda fattura.

**Hosting che bloccano la posta in uscita.** Diverse piattaforme chiudono le
porte SMTP (25, 465, 587) sui piani d'ingresso — Railway lo fa su Free, Trial e
Hobby — e il collegamento non viene rifiutato: resta muto fino allo scadere
dell'attesa. Il messaggio d'errore lo dice, perché «server non raggiungibile»
manda a cercare il problema nel posto sbagliato. La guida di configurazione lo
ripete come avvertenza (`step.smtp_may_be_blocked`).

Sicurezza: solo TLS implicito (465/993) o STARTTLS, certificato e nome host
verificati; la password non compare in nessun messaggio d'errore.

Il preset manuale `sdipec` resta per chi spedisce a mano: nessuna credenziale,
il pacchetto produce il file.

## SdICoop, per i canali accreditati

SdICoop è SOAP su HTTPS con autenticazione a certificato, e si apre solo a un
canale accreditato sul Sistema di Accreditamento
(https://accreditamento.fatturapa.gov.it/): accordo di servizio, certificati
rilasciati lì, test di interoperabilità, passaggio in produzione. Un ristorante
o una palestra non lo fa; un intermediario sì. Il pacchetto implementa la parte
che si può scrivere e controllare **senza** accreditamento, contro i WSDL e gli
XSD ufficiali (vendorizzati in `tests/schemas/sdicoop`, con le impronte):

Il preset `sdicoop` porta la guida (accordo di servizio, certificati, test di
interoperabilità, in 31 lingue) e i campi del certificato client; l'indirizzo
resta da inserire, perché arriva con l'accordo.

```python
from einvoice import TransportConfig, get_transport

t = get_transport("sdicoop", TransportConfig(
    name="sdicoop",
    base_url="https://…/ricevi_file",               # dal tuo accordo di servizio
    extra={"client_cert": "sdi-client.pem", "client_key": "sdi-client.key",
           "ca_file": "ca-sdi.pem", "notifica_url": "https://…/ricevi_notifica",
           "environment": "test"},
))
risultato = await t.transmit(rendered, invoice)      # sdi_id = IdentificativoSdI
```

- **SdIRiceviFile** (`transmit`): un file per chiamata, massimo 5 MB, MTOM come
  prescrive §3.1.2 (`extra["mtom"] = False` per il base64 in linea). Un `Errore`
  nella risposta (EI01 file vuoto, EI02 servizio non disponibile, EI03 utente
  non abilitato, EI04 tipo file non corretto) è uno stato `error`; per EI02
  `raw["retryable"]` è vero. Una risposta persa è `unknown`, come per la PEC.
- **SdIRiceviNotifica** (`send_customer_outcome`): l'esito del committente
  (`EC`); `ES00` porta lo scarto dell'esito (`SE`), letto.
- **I tuoi endpoint.** SdI chiama un servizio *tuo* — TrasmissioneFatture per
  le ricevute di ciò che hai inviato, RicezioneFatture per le fatture che
  ricevi. Il pacchetto non è un server web e non ne sceglie uno: legge la
  richiesta e scrive la risposta, byte dentro e byte fuori. **Chi chiama lo
  decide il server web**: l'endpoint va aperto solo in TLS a mutua
  autenticazione, col certificato client di SdI che arriva con l'accordo.
  `parse_sdicoop_request` legge il messaggio ma non sa chi l'ha mandato, e un
  endpoint aperto a tutti riceverebbe ricevute e fatture da chiunque.

```python
from einvoice import parse_sdicoop_request, sdicoop_response, sdicoop_fault, SdiCoopFault

try:
    messaggio = parse_sdicoop_request(corpo, request.headers["content-type"])
except SdiCoopFault as exc:
    stato, intestazioni, risposta = sdicoop_fault(str(exc))     # SdI riproverà
else:
    if messaggio.operation == "RiceviFatture":
        archivia(messaggio.invoice_xml, messaggio.receipt)      # .p7m già aperto, MT letto
    elif messaggio.receipt:
        lifecycle.apply(messaggio.to_notification())
    stato, intestazioni, risposta = sdicoop_response(messaggio) # ER01, oppure 202 vuoto
```

`RiceviFatture` ha una risposta nel WSDL (`Esito` = `ER01`, presa in carico):
va data solo quando la fattura è conservata. Le altre operazioni sono a senso
unico e si chiudono con un `202` senza corpo, come vuole il WS-I Basic Profile.
Una ricevuta illeggibile in una chiamata ben formata non solleva: la chiamata va
confermata (altrimenti SdI la ripete) e il motivo resta in `problem`.

Cosa **non** è verificato e non è dichiarato tale: gli indirizzi veri (arrivano
con l'accordo; quelli dei WSDL, `http://servizi.fatturapa.it/…`, sono di
produzione e in `http://` mentre la specifica impone HTTPS, quindi il pacchetto
non li usa come predefiniti), il comportamento dei server di SdI, i certificati.
I certificati client di SdI pubblicati sul sito (`sdi_client_test.cer_`,
`sdi_client_prod.cer_`) sono scaduti nel 2020 e nel 2018: quelli in uso arrivano
dal Sistema di Accreditamento. Non c'è un servizio di stato da interrogare:
`fetch_status` lo dice invece di inventarne uno. SDIFTP non è implementato.

## Ambienti di prova

Il pacchetto ha il suo, che non manda niente a nessuno: il **mock** (vedi
[MOCK.md](MOCK.md)). Quelli dei fornitori sono un'altra cosa — un sistema vero,
con credenziali vere, che non consegna — e ogni preset dice cosa la
documentazione del fornitore pubblica al riguardo, con la fonte e la data:

| `sandbox_status` | Significa | L'interruttore `sandbox=True` |
|---|---|---|
| `public` | Ambiente di prova a un indirizzo pubblicato (`sandbox_url`) | Sposta il collegamento lì |
| `credentials` | Stesso indirizzo, la prova la sceglie la credenziale (una chiave `ik_test_`) | Non basta: serve la credenziale di prova |
| `private` | Esiste, l'indirizzo arriva con l'account o l'accreditamento | Non basta: l'indirizzo va inserito come `base_url` |
| `none` | La documentazione dice che non c'è | Non cambia niente: **ogni invio è vero** |
| `unknown` | Niente di pubblicato | Non cambia niente: chiedere al fornitore |

`preset.sandbox_switches_host` dice se l'interruttore basta; la guida di
configurazione (`setup_guide(key)["sandbox"]`) porta stato, indirizzo, accesso,
fonte, data e note, e aggiunge l'avvertenza `step.sandbox_switch_inert` dove
l'interruttore non sposta niente. Prima ogni piattaforma senza `sandbox_url`
riceveva la stessa frase — «tieni acceso il modo test della piattaforma» — anche
dove un modo test non esiste.

### Cosa dicono le fonti (lette l'08/12/2026)

| Fornitore / canale | Ambiente di prova | Indirizzo | Accesso | Cosa non fa | Fonte |
|---|---|---|---|---|---|
| SdI — SdICoop, SDIFTP | Sì | Non pubblicato (Sistema di Accreditamento) | Canali accreditati; è l'ambiente dei test di interoperabilità | File «privi di valore legale», non trasmessi; i test «non riguardano il contenuto dei file»; tetto giornaliero di invii | [sperimentazione](https://www.fatturapa.gov.it/it/sistemainterscambio/sperimentazione/) |
| SdI — PEC | No | — | — | Ogni messaggio è una trasmissione vera | Specifiche SdI 1.8.4 §3.1.1 |
| SdI — invio web, Fatture e Corrispettivi | No | — | — | Ogni file caricato è vero | Specifiche SdI 1.8.4 §3.1.5 |
| Aruba | Sì | `demows.` / `demoauth.fatturazioneelettronica.aruba.it` | Su richiesta («tramite uno specifico accreditamento»), utenze Premium | Il simulatore SdI esiste solo in Demo (`simulate_sdi_notification`) | [apidoc](https://fatturazioneelettronica.aruba.it/apidoc/docs.html) |
| Fatture in Cloud | No | — | Account standard, piano Trial | L'invio a SdI c'è solo sui piani a pagamento ed è vero | [developer account](https://developers.fattureincloud.it/docs/developer-account/) |
| Openapi SDI (`openapi_it`) | Sì | `https://test.sdi.openapi.it` | Gratuita, token dalla console | Non dice se simula le notifiche; c'è `POST /simulate` | [documentazione](https://console.openapi.com/apis/sdi/documentation) |
| Invoicetronic | Sì | Stesso host, chiave `ik_test_` | Gratuita alla registrazione | Nessun contatto con SdI; esiti simulati a cicli orari; scarto sempre 00404 | [sandbox](https://invoicetronic.com/en/docs/sandbox/) |
| Fattura Elettronica API | Sì | `https://fattura-elettronica-api.it/ws2.0/test` | Non dichiarato | Non dichiarato | [documentazione 2.0](https://www.fattura-elettronica-api.it/documentazione2.0/) |
| A-Cube (nessun preset) | Sì | Login con `environment=sandbox`; host IT di prova non pubblicato | Account | «no documents reach tax authorities» | [authentication](https://docs.acubeapi.com/documentation/common/authentication) |
| Fattura24 | No | — | — | La documentazione consiglia una prova sull'indirizzo reale | [API](https://www.fattura24.com/api/introduzione/) |
| Billit | Sì | `https://api.sandbox.billit.be` | Account di prova separato | Il traffico va a «test e-invoice networks» | [sandbox vs production](https://docs.billit.be/docs/sandbox-vs-production-1.md) |
| Rete Peppol | Sì, per i Service Provider | — | Membri OpenPeppol con certificato AP di prova; Testbed | Autovalutazione e prova per il certificato di produzione | [join](https://peppol.org/join/), [testbed](https://peppol.org/tools-support/testbed/) |
| Fiscozen, TeamSystem/Agyo, Zucchetti, InfoCert, Namirial, Register.it, Libero SiFattura, Danea, Notartel, Credemtel, NemHandel, Digipoort, Basware, Sovos | Non documentato pubblicamente | — | — | — | Siti dei fornitori (nessuna documentazione per sviluppatori che ne parli) |
| Wolters Kluwer, Storecove, Chorus Pro/PISTE, e-Factura ANAF, DATEV, Maventa, Tradeshift, B2Brouter, Avalara, eBill, Pagero, ecosio | Non verificato | — | — | — | Pagine ufficiali non leggibili l'08/12/2026 (dietro login, 403/404, host inesistenti) |

KSeF e FACe sono documentati nei rispettivi preset e in [KSEF.md](KSEF.md).

## Cosa è cambiato nei trasporti esistenti

- **Aruba**, riletto sulla documentazione pubblicata: accesso in
  `application/x-www-form-urlencoded` con `grant_type=password` (era JSON),
  token rinnovato prima della scadenza (30 minuti) e una volta sola su `401`,
  upload con i soli campi documentati e `uploadSigned` per i file già firmati,
  stato da `getByFilename` con le parole di Aruba («Non consegnata», «Recapito
  impossibile», «Decorrenza termini»… prima tornavano `unknown`), callback
  `createNotification` letto dal file della notifica (`notifyXmlBase64`), così uno
  scarto arriva con i suoi codici. «Consegnata» è ora `delivered`, non
  `accepted`.
- **Fatture in Cloud** (`fattureincloud`): se il documento è creato ma l'invio a
  SdI fallisce, il risultato non dice più «inviato a SdI». Stato `error` con
  l'id del documento e `send_existing(id)` per ritentare solo l'invio.
- **Hub configurabile**: costruito col nome di un preset senza `base_url`, usa
  l'indirizzo del preset — quello di prova se `sandbox` è acceso — e i suoi nomi
  dei campi. Nuove chiavi `body_format` (`xml` per chi vuole il file così com'è,
  come Openapi) e `status_field`. L'id del documento nel percorso dello stato è
  codificato.
- **HTTP** (`_http.request_json`): ritenta solo `GET`/`HEAD` (503, 429, errori di
  rete); una scrittura con risposta persa solleva `status="unknown"`; i segreti
  della richiesta sono mascherati nei messaggi e in `raw`; i reindirizzamenti non
  si seguono.
- **`.p7m` ricevuti**: `extract_p7m` apre la busta (DER, BER, base64, firme
  annidate) con la libreria standard. **Non verifica la firma**: vedi
  [SIGNING.md](SIGNING.md).
