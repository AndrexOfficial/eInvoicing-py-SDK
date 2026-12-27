# Prima di accendere la produzione

Per chi ha già provato nel simulatore e, dove esiste, nella sandbox del fornitore. Una fattura trasmessa è un documento
fiscale: per annullarla ne serve un altro. Questa pagina va letta insieme a chi tiene la contabilità.

## Chi risponde di che cosa

- **Dell'emissione risponde chi vende**, anche quando la fattura la manda un altro: chi cede il bene «emette fattura […]
  o, ferma restando la sua responsabilità, assicura che la stessa sia emessa, per suo conto, […] da un terzo» (art. 21
  c.1 DPR 633/72; dal 2027 art. 72 c.1 D.Lgs. 10/2026).
- **Il pacchetto è un programma con licenza MIT**, fornito com'è e senza garanzie ([LICENSE](../LICENSE)). Non dà
  pareri: aliquote, nature e termini sono dati con una fonte e una data, e la scelta per un caso concreto è di una
  persona.
- **Chi emette per i propri clienti** scrive nel contratto chi trasmette, chi conserva e chi guarda gli scarti.

Prima della prima fattura vera, un commercialista guarda un file per ogni caso che l'applicazione produce: aliquota
ordinaria e ridotta, esenzione, nota di credito, cliente senza partita IVA, pubblica amministrazione, estero.

## Credenziali e dati personali

- Le credenziali stanno in un archivio di segreti, una per emittente e una per ambiente. Mai nel codice, in un
  repository o in un esempio di configurazione.
- Il pacchetto le maschera negli errori e nei log, e i suoi messaggi nominano il campo e la riga, senza il contenuto.
  `exc.raw` è la risposta del fornitore: può contenere dati del cliente, quindi si salva dove stanno le fatture.
- `httpx` scrive da sé una riga per richiesta, con l'indirizzo intero: `logging.getLogger("httpx")` va portato a
  `WARNING`.
- Un certificato di firma ha una scadenza. `inspect_p12` la dice quando lo si carica, e un controllo quotidiano avvisa
  un mese prima ([SIGNING.md](SIGNING.md)).

## Ambienti

La produzione si chiede per nome, `environment="production"`, e quel valore sta solo nella configurazione di
produzione. Staging, CI e portatili hanno `EINVOICE_ENVIRONMENT=sandbox` (o `simulator`), che ferma un invio vero anche
se la configurazione è stata copiata. `einvoice check-provider <chiave> --environment production` dice dove andrebbe un
documento e prova l'accesso senza mandarne. Le regole e la lista per il passaggio sono in
[ENVIRONMENTS.md](ENVIRONMENTS.md#dalla-prova-alla-produzione).

Il primo documento vero è uno solo, concordato con chi lo riceve, e una persona ne segue l'esito fino alla fine.

## Numerazione

Il pacchetto dà una forma ai numeri e li controlla. Assegnarli è del database.

| Contatore | Quando avanza | Riparte |
|---|---|---|
| numero della fattura, uno per emittente e serie | nella transazione che crea la fattura | a gennaio, se l'anno è nel numero |
| progressivo del file, uno per chi trasmette | a ogni file scritto, anche per una fattura corretta | mai: SdI accetta un nome una volta sola |

- Un contatore è una riga bloccata (`SELECT … FOR UPDATE`) o una sequenza con un vincolo di unicità. Contare le fatture
  già emesse (`COUNT(*) + 1`) dà lo stesso numero a due richieste insieme.
- Il progressivo si passa come intero: `get_renderer("fatturapa", progressivo_invio=n)`. Senza, ogni file si chiama
  `_00001` e SdI scarta il secondo con 00002. Un fornitore che dà lui il nome al file, come Aruba, non lo usa.
- `check_sequence` trova buchi, doppioni e date che tornano indietro: si fa girare prima di ogni liquidazione.

## Riprese dopo un errore

**Prima si salva, poi si trasmette.** Numero, progressivo e file stanno nel database prima che parta la richiesta. Lo
schema completo è in [INTEGRATION.md](INTEGRATION.md#3-emettere-prima-si-salva-poi-si-trasmette).

| Che cosa è successo | Che cosa fa il programma |
|---|---|
| errore con `retryable` | rimanda lo stesso file, dopo `retry_after` se c'è, a intervalli crescenti e con un limite |
| `OutcomeUnknown`, il processo è morto durante l'invio, o la richiesta web è stata annullata | `transport.recover`, e rimanda solo con `safe_to_resend` |
| `EngineResult.archive_error` | la fattura è partita e l'archivio no: ripete solo `archive.store` |
| `DocumentRejected`, `CredentialsRejected`, `ProviderConfigError` | si ferma e avvisa una persona |
| scarto di SdI | avvisa una persona |

**Una fattura scartata non è emessa.** L'Agenzia indica di correggerla e rimandarla entro cinque giorni dalla notifica
di scarto, preferibilmente con lo stesso numero e la stessa data; dove non si può, con un numero nuovo collegato al
precedente o con una numerazione che lo dica, come `1/R` (circolare 13/E del 2 luglio 2018, § 1.6). Il file corretto ha
in ogni caso un progressivo nuovo. Lo scarto non chiede una nota di credito.

Il termine non aspetta: una fattura immediata si emette entro dodici giorni dall'operazione, una differita entro il 15
del mese dopo ([DOCUMENTS.md](DOCUMENTS.md#i-termini-di-emissione)). Uno scarto visto dopo due settimane è già in
ritardo.

## Ciò che arriva da fuori

- **Notifiche.** L'indirizzo è pubblico. Si verifica la firma sul corpo in byte (`verify_webhook`), si risponde subito e
  si lavora dopo. Dove il fornitore non firma, la notifica è solo un avviso: lo stato si rilegge.
- **File caricati o ricevuti.** Il limite sul peso lo mette chi riceve, prima di leggere: 30 MB coprono ogni fattura
  italiana. Il pacchetto rifiuta entità, DTD esterne, documenti troppo profondi o con troppi marcatori
  ([PERFORMANCE.md](PERFORMANCE.md#i-limiti-sui-file-ricevuti)).
- **Nomi.** Un allegato si salva con `attachment.safe_filename`: il nome originale può essere un percorso.
- **Totali.** Di una fattura ricevuta si confrontano righe e totale dichiarato (`compare_declared_totals`) prima di
  pagarla. Aprire un `.p7m` non ne verifica la firma.

## Processi e thread

| Che cosa | Si può condividere |
|---|---|
| le funzioni, i dati e i renderer | sì, fra thread |
| un trasporto | sì, fra le richieste di uno stesso emittente. Con molti emittenti se ne costruisce uno per ciascuno |
| un `Invoice`, un `Lifecycle` | no: sono oggetti normali, li modifica uno alla volta |
| la catena VERI\*FACTU (`Chain`) | no: `append` va sotto un lucchetto del database, perché ogni registro contiene l'impronta di quello prima |

`register_renderer`, `register_transport` e le altre registrazioni si fanno all'avvio. Resa, lettura e PDF occupano il
processore: in un servizio `async` i documenti grandi vanno in un thread ([PERFORMANCE.md](PERFORMANCE.md)). I calcoli
vogliono la precisione normale di `decimal`: chi la abbassa per tutto il thread riceve un errore.

## Conservazione

Una fattura elettronica si conserva in modo elettronico **a norma**, sia da chi la emette sia da chi la riceve (art. 39
DPR 633/72; dal 2027 art. 95 D.Lgs. 10/2026), per dieci anni dall'ultima registrazione (art. 2220 c.c.). Una copia in
una cartella, in un bucket o in un database non basta.

| Strada | Che cosa fa il pacchetto |
|---|---|
| il servizio gratuito dell'Agenzia delle entrate, per ciò che passa da SdI | niente: l'emittente firma l'accordo nel portale «Fatture e Corrispettivi». Chi non ha firmato non ha la conservazione |
| un conservatore | `build_conservation_package` prepara il pacchetto da consegnargli, `WebhookConservationProvider` lo manda dove il conservatore ha un indirizzo HTTP |
| la conservazione compresa nel contratto del fornitore | niente: si controlla nel contratto che ci sia, e per quanti anni |

Accanto alla fattura si conservano le ricevute di SdI. Il file si conserva com'è partito e non si rigenera: una versione
nuova del pacchetto può scrivere gli stessi dati in un altro ordine. `FileArchive` è una cartella per lo sviluppo.

Un processo con `EINVOICE_ENVIRONMENT=sandbox` o `EINVOICE_BLOCK_PRODUCTION=1` non manda niente al conservatore: per
provare la consegna si dà a `WebhookConservationProvider` un indirizzo di prova e `environment="sandbox"`.

## Controlli periodici

| Quando | Che cosa |
|---|---|
| ogni giorno | documenti senza esito da più di un giorno, scarti non corretti, invii rimasti a metà |
| ogni giorno | scadenza di certificati, password e gettoni dei fornitori. Dal 2027 scade anche il token di [KSeF](KSEF.md#lo-stato-delle-regole-26122026) |
| quando cambia un POS o un registratore | la comunicazione del collegamento all'Agenzia ([POS.md](POS.md#il-collegamento-pos--registratore)) |
| ogni mese | `check_sequence` sulla numerazione; i registri contro ciò che risulta trasmesso |
| ogni mese | che la conservazione abbia preso i documenti del mese prima |
| a gennaio e a luglio | il nuovo tasso di mora (`rates_known_until`), il saggio legale, le aliquote cambiate |
| a ogni versione del pacchetto | la voce «Aggiornare» del [CHANGELOG](../CHANGELOG.md), e la suite della propria applicazione nel simulatore |

Le regole cambiano a data fissa. Dall'11 gennaio 2027 SdI usa le specifiche tecniche 1.10 del formato e lo schema 1.2.4:
il pacchetto le conosce già. Il testo unico IVA si applica dal 1° gennaio 2027 e cambia gli articoli da citare.

## Che cosa il pacchetto non fa

- Non tiene la contabilità: `vat_ledger` calcola registri e liquidazioni da ciò che gli si passa, e i dati che gli
  mancano non li può segnalare tutti.
- Non conserva a norma, non è un conservatore e non è un intermediario.
- Non è un registratore telematico: uno scontrino di `einvoice.receipt` è una copia di cortesia, il documento
  commerciale valido esce da un dispositivo omologato.
- Non chiede a VIES o all'anagrafe tributaria se una partita IVA esiste. Controlla che sia scritta bene.
- Non verifica la firma di un `.p7m` ricevuto, e non produce il PDF/A-3 di Factur-X: ne scrive l'XML.
- Non manda posta ai clienti, non pianifica lavori e non salva niente: lo fa l'applicazione.
- Non è mai stato provato con il servizio vero di un fornitore o di un'autorità. Che cosa è stato verificato, e come, è
  in [COVERAGE.md](COVERAGE.md).

## Lista

- [ ] Un commercialista ha visto un file per ogni caso che l'applicazione produce.
- [ ] Le credenziali di produzione sono in un archivio di segreti, e staging e CI hanno `EINVOICE_ENVIRONMENT`.
- [ ] `einvoice check-provider <chiave> --environment production` esce con 0.
- [ ] Numero e progressivo sono due contatori del database, provati con due richieste insieme.
- [ ] Il file è salvato prima dell'invio. Un processo ucciso a metà lascia un documento che si riprende con `recover`.
- [ ] Nel simulatore l'applicazione ha gestito `delivered`, `rejected:00404`, `rate_limited:30` e `timeout_after`.
- [ ] Uno scarto avvisa una persona lo stesso giorno.
- [ ] Le notifiche verificano la firma, e quelle doppie non fanno danni.
- [ ] La conservazione è attiva: accordo firmato con l'Agenzia, o contratto con un conservatore.
- [ ] Certificati e password hanno un avviso prima della scadenza.
- [ ] La versione del pacchetto è fissata, e un aggiornamento passa prima da staging.
- [ ] Il primo documento è uno solo, e una persona ne segue l'esito.

## Fonti

Lette il 26 dicembre 2026:

- Circolare 13/E del 2 luglio 2018, § 1.6 (fattura scartata):
  https://def.finanze.it/DocTribFrontend/getContent.do?id=%7BCCCD0442-6CE8-4382-B3C0-64FF03D8F20E%7D
- Conservazione delle fatture elettroniche, Agenzia delle entrate:
  https://www.agenziaentrate.gov.it/portale/aree-tematiche/fatturazione-elettronica/guida-fatturazione-elettronica/come-predisporre-inviare-ricevere-fe/come-si-conservano-fe
  e il suo servizio gratuito:
  https://www.agenziaentrate.gov.it/portale/aree-tematiche/fatturazione-elettronica/guida-fatturazione-elettronica/i-servizi-dell-agenzia-fe/servizio-conservazione-elettronica
- Codice civile, art. 2220:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:regio.decreto:1942-03-16;262:2~art2220
- D.Lgs. 19 gennaio 2026 n. 10, testo unico IVA, artt. 72, 77 c.11 e 95:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2026-01-19;10
- Specifiche tecniche di SdI e del formato:
  https://www.fatturapa.gov.it/it/norme-e-regole/DocumentazioneSDI/
