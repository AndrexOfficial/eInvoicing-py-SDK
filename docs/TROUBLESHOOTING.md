# Errori frequenti

Che cosa vuol dire un errore e che cosa fare. I messaggi fra virgolette sono quelli del pacchetto; i codici di SdI con
la loro descrizione vengono da `einvoice.sdi_codes`.

## Prima di tutto

```bash
python -c "import einvoice; print(einvoice.__version__, einvoice.__file__)"
einvoice check fattura.json                     # i dubbi sul documento
einvoice check-provider aruba --json            # che cosa manca per trasmettere
```

Tutti gli errori del pacchetto discendono da `EInvoiceError`. Quelli di un fornitore (`ProviderError`) hanno `reason`,
un codice fisso da salvare, e `retryable`, che dice se si può rimandare.

## Installazione

| Sintomo | Perché | Che cosa fare |
|---|---|---|
| `ImportError: cannot import name 'Invoice' from 'einvoice'` | È installato l'altro progetto che su PyPI si chiama `einvoice` | `pip uninstall einvoice`, poi l'installazione di [QUICKSTART.md](QUICKSTART.md#installazione) |
| «httpx non installato» | Manca l'extra per trasmettere | Installare con `[providers]` |
| `SigningUnavailable`, `PdfUnavailable` | Manca l'extra per firmare o per il PDF | Installare con `[signing]` o `[pdf]` |

## La fattura non passa il controllo

| Messaggio | Che cosa fare |
|---|---|
| «serve P.IVA oppure Codice Fiscale» | Un cliente italiano ha almeno uno dei due. Per un consumatore basta `tax_code` |
| «CAP non valido (5 cifre)» | Un indirizzo italiano vuole il CAP. Per un cliente estero indicare `country` nell'indirizzo |
| «aliquota 0 richiede una Natura IVA» | Dire perché non c'è IVA: `LineItem(..., vat_rate=0, nature="N4")` |
| «deve essere di 7 caratteri» | Il codice destinatario di un privato ha 7 caratteri, quello di un ufficio pubblico 6. Senza codice si lascia vuoto |
| «deve contenere almeno una cifra» | SdI scarta un numero di fattura senza cifre (00425) |
| «serve un datetime.date, non datetime» | Passare `.date()`: l'ora non fa parte della data del documento |
| «non un documento 'proforma'» | Una pro forma si converte prima con `to_invoice(number=…, date=…)` |

Un rilievo di `check()` non ferma niente. Il più frequente, «la partita IVA non supera la validazione», è quasi sempre
un errore di battitura del cliente, che SdI scarta con 00305.

## Il trasporto non parte

| Errore | Che cosa fare |
|---|---|
| `ProviderConfigError`, «credenziali mancanti» | Il messaggio le elenca. `check_provider` le dice prima di costruire il trasporto |
| `ProviderConfigError`, «non sa ancora inviare a questo fornitore» | Il fornitore c'è, l'adattatore no. Il simulatore risponde in una forma generica, utile a provare stati ed errori. Per inviare davvero serve un altro fornitore |
| `SandboxUnavailable` | Il fornitore non ha un ambiente di prova, o ne ha uno che da qui non si riconosce. Il messaggio elenca le strade ([ENVIRONMENTS.md](ENVIRONMENTS.md)) |
| `ProductionBlocked` | Il processo ha `EINVOICE_ENVIRONMENT` o `EINVOICE_BLOCK_PRODUCTION`. Su staging è giusto così; dove i documenti sono veri si toglie la variabile |
| «Ambiente sconosciuto in EINVOICE_ENVIRONMENT» | Un valore scritto male ferma tutto di proposito: gli ambienti sono `production`, `sandbox`, `simulator`, e `test` vale `sandbox` |
| «non è un indirizzo da usare così com'è» | L'indirizzo si scrive per intero, con `https://` e senza utente né password dentro: quelli vanno fra le credenziali |
| L'avviso `SandboxNotApplied` | `sandbox=True` con quel fornitore non sposta niente, e i documenti sono **veri**. Con `environment="test"` la prova è una prova ([ENVIRONMENTS.md](ENVIRONMENTS.md#con-sandbox-come-nella-012)) |

## L'invio non riesce

| Errore | `retryable` | Che cosa è successo | Che cosa fare |
|---|---|---|---|
| `CredentialsRejected` | no | Credenziali sbagliate, scadute o senza permessi | Correggerle. Non riprovare a ripetizione: qualche fornitore blocca l'account |
| `RateLimited` | sì | Troppe richieste, il documento non è stato preso | Aspettare `retry_after` secondi |
| `ProviderUnreachable` | sì | Il servizio non risponde e il documento non è partito | Rimandare più tardi, a intervalli crescenti |
| `DocumentRejected` | no | Il fornitore ha letto il documento e lo ha respinto | Correggere: il motivo è nel messaggio e in `raw` |
| `OutcomeUnknown` | no | La risposta si è persa, o è un guasto interno (500, 502, 504): il documento può essere arrivato | `transport.recover(...)`, **mai** un secondo invio |

Anche «la risposta all'invio non porta l'identificativo» è un `OutcomeUnknown`: il fornitore ha risposto 200, ma il
documento può essere arrivato oppure no.

`recover` cerca il documento dal fornitore e risponde `received`, `not_received` o `unknown`. Si rimanda solo se
`safe_to_resend` è vero. L'esempio completo è [send_in_simulator.py](../examples/send_in_simulator.py).

## SdI ha scartato la fattura

Lo scarto arriva con la notifica `NS`, che porta uno o più codici. `notification.raw["errors"]` li elenca tutti,
`message` dice solo il primo:

```python
from einvoice import describe_sdi_error

print(describe_sdi_error("00311").hint)
```

- Una fattura scartata **non è emessa**: si corregge e si rimanda.
- Il file corretto vuole un **progressivo nuovo** nel nome, altrimenti arriva 00002.
- 00002 e 00404 di solito dicono che la fattura era già arrivata: si controlla prima di rimandare.
- La mancata consegna (`MC`) non è uno scarto: la fattura è emessa e il cliente la trova nella sua area riservata.

I codici che dipendono da ciò che si scrive nella fattura. SdI non pubblica una classifica di quelli più frequenti;
l'elenco intero è `SDI_ERRORS`.

| Codice | Significato | Che cosa fare |
|---|---|---|
| 00002 | Nome file duplicato | Questo nome è già stato usato dallo stesso trasmittente: dare al file un progressivo nuovo. Se è un secondo invio della stessa fattura, non ritrasmetterla. |
| 00200 | File non conforme al formato | Il file non rispetta lo schema: la descrizione nella ricevuta indica l'elemento. Rigenerare il file dopo la correzione. |
| 00305 | Partita IVA del cessionario non valida | La partita IVA del cliente non risulta in anagrafe tributaria: verificarla col cliente prima di riemettere. |
| 00306 | Codice fiscale del cessionario non valido | Il codice fiscale del cliente non risulta in anagrafe tributaria. |
| 00311 | Codice destinatario non valido | Il codice non esiste: chiederlo di nuovo al cliente (per la pubblica amministrazione è il codice univoco ufficio dell'IPA). |
| 00312 | Codice destinatario non attivo | Il codice esiste ma il canale non è attivo: chiedere al cliente un codice o una PEC validi. |
| 00324 | Partita IVA e codice fiscale del cessionario non coerenti | I due identificativi del cliente non appartengono allo stesso soggetto: tenerne uno solo o correggerli. |
| 00399 | Cliente presente nell'indice della pubblica amministrazione, fattura nel formato per i privati (FPR12) | Il cliente è un ente pubblico: emettere la fattura nel formato FPA12 con il codice univoco dell'ufficio. |
| 00400 | Natura non presente a fronte di aliquota IVA pari a zero | Ogni riga a IVA zero deve dire perché: indicare la natura dell'operazione. |
| 00403 | Data della fattura successiva alla data di ricezione | La fattura porta una data futura: correggere la data. |
| 00404 | Fattura duplicata | Esiste già una fattura con lo stesso emittente, anno e numero. Se è la stessa, non va ritrasmessa; se è un'altra, cambiare il numero. |
| 00418 | Data della fattura antecedente a quella del documento collegato | Una nota di credito non può precedere la fattura che rettifica: controllare le due date. |
| 00427 | Codice destinatario di lunghezza non coerente col formato di trasmissione | Sei caratteri verso la pubblica amministrazione (FPA12), sette verso i privati (FPR12). |
| 00460 | Importo superiore al limite della fattura semplificata | La fattura semplificata non può superare 400 euro: emettere una fattura ordinaria (il limite non vale per i regimi RF19 e RF20 e per le rettifiche). |

`MockEnvironment().simulate(invoice).findings` applica i controlli che dipendono dal documento senza trasmettere niente
([MOCK.md](MOCK.md)). Gli altri dipendono dagli archivi dell'Agenzia e si scoprono solo con l'invio.

## L'esito non arriva

- **Il fornitore non chiama.** Verificare l'indirizzo delle notifiche nel suo pannello, e che risponda dalla rete
  pubblica. Intanto `transport.fetch_status(provider_id)` legge lo stato.
- **Le notifiche rispondono 401.** `verify_webhook` vuole il corpo **com'è arrivato**, in byte: un JSON riletto e
  riscritto cambia. Le altre cause sono il segreto di un altro ambiente e un orologio fuori ora.
- **Lo stato resta indietro.** Una notifica in ritardo o doppia non riporta la fattura all'indietro:
  `lifecycle.audit_trail()` la mostra con `ignored`.

## Le fatture dei fornitori non arrivano

| Sintomo | Perché | Che cosa fare |
|---|---|---|
| `NotSupported` | Da quel canale non si riceve, o il pacchetto non sa ancora farlo | `transport.operations` lo dice prima, [PROVIDERS.md](PROVIDERS.md#che-cosa-si-fa-da-qui) per tutti |
| L'elenco è vuoto e nel portale ci sono | La chiave non ha il permesso di leggerle, o manca l'azienda (`company_id`) | Il permesso di ogni fornitore è in [TRANSPORT.md](TRANSPORT.md#canali-inclusi) |
| Con `confirm=True` una fattura non torna più | Era stata confermata, o il fornitore la segna da solo quando la si scarica (Invoicetronic) | Si riprende per periodo, con `received(since=…)` |
| `document.problem` | Quel file non si è scaricato, gli altri sì | Si ritenta con `fetch_received(provider_id)` |
| La stessa fattura due volte | Chi riprende da un giorno prima ne ritrova alcune | Si salta con `skip`, che riconosce `provider_id` ([RECEIVING.md](RECEIVING.md#da-dove-riprendere)) |

## Un file ricevuto non si legge

| Messaggio | Che cosa fare |
|---|---|
| «è un file firmato (.p7m)» | Aprirlo con `unwrap_signed_file(nome, contenuto)` |
| «è un PDF: serve il file XML della fattura» | È la copia di cortesia: chiedere l'XML |
| «Formato non riconosciuto» | Il messaggio dice la radice trovata. Chi rinomina gli spazi dei nomi si legge con `standard=` |
| Più fatture nello stesso file | `parse_invoices` le restituisce tutte; `parse_invoice` si ferma e dice quante sono |
| Il totale non torna | `compare_declared_totals` dice di quanto: prima di pagare si chiede al fornitore |

## Il PDF e la firma

| Sintomo | Che cosa fare |
|---|---|
| `PdfFontUnavailable` | Nessun font del sistema copre quei caratteri. Su Debian: `fonts-dejavu-core`, `fonts-noto-core`, `fonts-noto-cjk` |
| «PKCS#12 non valido o passphrase errata» | Passphrase sbagliata, oppure un file che non è un `.p12` |
| Certificato scaduto | `inspect_p12` dice la scadenza: si controlla quando lo si carica e poi ogni giorno ([SIGNING.md](SIGNING.md)) |

## Il registratore telematico

`outcome.message("it")` dice che cosa è successo e che cosa fare, e `outcome.detail` le parole del costruttore. I casi
che si incontrano quando lo si collega:

| `outcome.problem` | Che cosa fare |
|---|---|
| `WRONG_SERVICE`, `WRONG_PROTOCOL` | Il servizio web dell'apparecchio va attivato, e su Custom va scelto il protocollo ([REGISTERS.md](REGISTERS.md#le-marche)) |
| `WRONG_REGISTER` | Risponde un'altra matricola: due apparecchi si sono scambiati l'indirizzo. Conviene darne uno fisso |
| `DEPARTMENT_MISSING` | Nessun reparto ha quell'aliquota o quella natura: si aggiunge nelle impostazioni, uguale a quello programmato |
| `PAYMENT_NOT_MAPPED` | Va detto a quale pagamento dell'apparecchio corrisponde |
| `CLOSURE_NEEDED` | La giornata precedente è ancora aperta: prima la chiusura |
| `TRAINING_MODE`, `LIVE_REGISTER` | L'apparecchio è in prova e le impostazioni dicono di no, o il contrario ([`training`](REGISTERS.md#le-impostazioni-di-un-registratore)) |
| `ANSWER_LOST`, con esito `UNKNOWN` | Si guarda la carta e si chiede con `Operation.settle(outcome)`. **Mai** ripetere la vendita |

Dal browser un permesso negato, un apparecchio spento e una porta sbagliata danno lo stesso «Failed to fetch»: si prova
prima con `Operation.check()` ([Dal browser](REGISTERS.md#dal-browser)).

## Chiedere aiuto

Una [segnalazione](https://github.com/AndrexOfficial/eInvoicing-py-SDK/issues) utile ha la versione del pacchetto e di
Python, il `code` del rilievo o il `reason` dell'errore, e un documento costruito con dati inventati che riproduce il
problema. Mai partite IVA, nomi, credenziali o file di clienti veri: i messaggi d'errore del pacchetto nominano il
campo e la riga e non il contenuto. Una vulnerabilità si segnala in privato: [SECURITY.md](../SECURITY.md).
