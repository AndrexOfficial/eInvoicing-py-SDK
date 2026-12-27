# Contribuire

In inglese: [CONTRIBUTING.md](CONTRIBUTING.md). Le due pagine dicono le stesse cose e si cambiano insieme.

Il pacchetto scrive **documenti fiscali che un'autorità accetta o scarta**: un errore diventa uno scarto, o una
fattura sbagliata già consegnata. Le regole qui sotto servono a questo, non allo stile.

- **Una fattura scartata, un difetto, un dato non più vero, una richiesta**: i modelli sono in
  [«New issue»](https://github.com/AndrexOfficial/eInvoicing-py-SDK/issues/new/choose).
- **Una falla di sicurezza**: in privato, come dice [SECURITY.md](SECURITY.md).
- **Una modifica grande**: prima se ne parla in una segnalazione.

Mai dati di persone o aziende vere, credenziali o fatture di clienti: né nel codice, né nelle
prove, né nelle segnalazioni. Partite IVA di fantasia che superano i controlli:
`01234567897`, `09876543217`.

## Partire

```bash
git clone https://github.com/AndrexOfficial/eInvoicing-py-SDK && cd eInvoicing-py-SDK
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest -q
ruff check .
mypy
```

La suite non usa la rete. Python dalla 3.11 in su.

## Le regole del codice

1. **Il nucleo non ha dipendenze.** `models`, `formats`, `countries`, `naming`, `serde`, `lifecycle` ed `enums`
   importano solo la libreria standard. `httpx`, `cryptography`, `lxml`, `reportlab` e `segno` sono extra, e si
   importano dentro la funzione che li usa: chi vuole solo l'XML installa il pacchetto dovunque. Un `import httpx` in
   cima a un file del nucleo è un difetto. `python scripts/smoke_core.py`, in un ambiente senza extra, lo dimostra.
2. **Gli importi sono `Decimal`**, anche nel JSON e nelle prove. `0.1 + 0.2 != 0.3` è il tipo di errore che sbaglia una
   fattura di un centesimo. Si arrotonda con `money.py` (`D`, `q2`, `q6`), che usa `ROUND_HALF_UP` come vogliono le regole
   italiane.
3. **Le regole di un paese stanno nel suo profilo**, in `countries.py`, o nel suo formato. Una stessa `Invoice` vale per un
   cedente italiano, tedesco, inglese o americano. Un `if country == "IT"` in `models.py` è un errore di posto.
4. **Ciò che arriva da fuori è ostile.** L'XML si apre con `_xml.parse_untrusted`, i cicli
   hanno un limite, un file rovinato dà `ValidationError`.
5. **Un messaggio d'errore non riporta dati personali né segreti.** Dice quale campo e quale
   riga (`_messages.py`).
6. **La produzione si chiede per nome.** Un trasporto manda le richieste con gli strumenti
   della classe `Transport`, che controllano l'ambiente. Un invio dall'esito sconosciuto non si
   ripete da solo.
7. **Nomi in inglese, documenti e messaggi in italiano.** Frasi brevi. Un commento dice ciò che
   il codice non dice. Funzioni corte, file sotto le 600 righe dove si può, tipi ovunque.

Com'è fatto il pacchetto lo racconta [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Le prove

**Ogni modifica ha una prova che senza di essa è rossa.** Lo si controlla davvero: si toglie la
modifica, si guarda la prova diventare rossa, si rimette. Una prova verde in tutti e due i casi non dice niente.

- Il nome dice il comportamento, non la funzione: `test_expiry_ends_only_the_expired_session`, e non `test_refresh_2`.
- Si confronta ciò che un commercialista riconosce (totali, elementi dell'XML, stati), non
  l'ordine delle chiamate.
- Di un XML si guardano gli elementi che contano per lo standard. Il confronto del documento intero si rompe per una
  formattazione che non conta, e nasconde le regressioni vere nel rumore.
- Un formato passa lo schema ufficiale, che sta in `tests/schemas/`, e il documento riletto
  ha gli stessi totali.
- Un trasporto si prova con il simulatore o con risposte costruite dalla documentazione del
  fornitore. Nessuna prova chiama un servizio vero.

## Dati: aliquote, obblighi, fornitori

- Un fatto entra con **la pagina ufficiale dove si legge** e il giorno in cui la si è letta. Un
  articolo di giornale aiuta a trovarla e non la sostituisce.
- Ciò che non si riesce a verificare resta vuoto, e lo si scrive. Un indirizzo indovinato fa
  partire una fattura verso il posto sbagliato.
- La data `*_VERIFIED_AS_OF` si sposta solo dopo aver riletto tutto il gruppo.
- `python scripts/vat_rates.py` confronta le aliquote con la banca dati della Commissione.

## Aggiungere un trasporto

**Prima di scrivere un modulo si guarda se basta `GenericHubTransport`.** Quasi tutti gli intermediari hanno la stessa forma
REST con altri nomi di campo, e basta una scheda, senza codice:
[docs/PROVIDERS.md](docs/PROVIDERS.md#aggiungere-un-fornitore). Una configurazione vale più di un modulo che nessuno può provare
con un contratto vero.

Un adattatore si scrive quando il giro è davvero diverso: un accesso in più passi, un documento campo per campo invece di un
XML, un certificato per la connessione. Si deriva da `Transport`, si scrivono `transmit` e `fetch_status` (e
`parse_notification` se il fornitore avvisa), si portano i suoi stati sulle costanti `STATUS_*` e lo si registra in
`transport/registry.py`: [docs/TRANSPORT.md](docs/TRANSPORT.md#aggiungere-un-canale).

Mai credenziali vere, né indirizzi che nessuno ha verificato. Finché il canale non è stato provato con un contratto vero la
scheda lo dice: un «da confermare sulla documentazione dell'account» vale più di un'ipotesi scritta con sicurezza.

## L'API pubblica

Che cosa è pubblico, e che cosa si promette, è in [docs/STABILITY.md](docs/STABILITY.md).

- Un argomento nuovo ha un valore predefinito ed è solo per nome. Un campo nuovo di una
  dataclass va in fondo.
- **Niente si toglie: si migliora o si affianca.** Tre prodotti usano il pacchetto, e aggiornano senza
  cambiare codice. Un nome nuovo convive con il vecchio, una regola che cambierebbe un comportamento si
  chiede per nome, e un modo vecchio che inganna emette un avviso:

  ```python
  import warnings

  from einvoice import EInvoiceWarning

  warnings.warn("old_name() resta; new_name() fa anche …", EInvoiceWarning, stacklevel=2)
  ```

- `python scripts/public_api.py --write` aggiorna la fotografia, e
  `python scripts/public_api.py --against tests/data/public_api_0.12.1.txt` deve rispondere «niente si
  rompe». `tests/test_upgrade_from_0_12.py` fa lo stesso per le chiamate, i valori predefiniti e le parole
  degli esiti. Anche i documenti: una guida si accorcia solo se ciò che diceva è ancora scritto altrove.

## I documenti

La suite li controlla: collegamenti, nomi importati, comandi di installazione. `README.md`,
`README.it.md` e le guide elencate in `tests/test_documentation.py` girano per intero, e un valore scritto dopo
`# →` è quello che il programma stampa davvero.

Il README è in due lingue e si cambia in tutte e due: `tests/test_documentation.py` confronta
titoli, tabelle, elenchi, codice, comandi e collegamenti, e legge dal codice i numeri che le
due pagine dichiarano. In quello inglese i collegamenti hanno l'indirizzo intero, perché finisce
nei metadati del pacchetto, dove un percorso relativo non porta a niente.

Due pagine escono dai dati e non si scrivono a mano:

```bash
python scripts/providers_table.py --write    # docs/PROVIDERS.md
python scripts/countries_table.py --write    # le tabelle di docs/COUNTRIES.md
```

## Che cosa entra, e che cosa no

Entrano formati, paesi, canali, controlli su regole pubblicate, correzioni ai dati.

Resta fuori ciò che vale per una sola applicazione: il suo database, il suo framework web, le sue
schermate. Il pacchetto è una libreria, e quella parte sta in chi la usa
([docs/INTEGRATION.md](docs/INTEGRATION.md)).

## Chi usa questo SDK, e come

Lo usano **TableOS**, **GymOS** e **RebOS**. Ognuno riceve nel proprio repository il file costruito di una versione, con la sua
impronta: [docs/DISTRIBUTION.md](docs/DISTRIBUTION.md). Una versione, mai un ramo: il pacchetto scrive documenti fiscali, e
`@main` cambierebbe i byte mandati a SdI fra due costruzioni dello stesso commit. Passare a un'altra versione è una modifica
esplicita, riletta come le altre, dopo le prove di quel prodotto: una suite verde qui dice che funziona il motore, non chi lo
usa.

I sorgenti non si copiano dentro un'applicazione. Prima della 0.4 lo si faceva, byte per byte, in due repository: le copie si
sono allontanate, e i due client di Aruba non erano d'accordo né sull'indirizzo d'accesso né sul percorso dell'invio. Al
massimo uno era giusto, e niente lo segnalava.

I tag sono versioni nude, **senza `v` davanti**: `0.13.0`, non `v0.13.0`. Un tag uscito non si sposta: chi installa da lì
troverebbe altri byte sotto lo stesso nome. I passi sono in [docs/RELEASING.md](docs/RELEASING.md); i rilasci li fa chi
mantiene il pacchetto.

Con una proposta accetti che il tuo contributo esca con la licenza [MIT](LICENSE) del progetto.
