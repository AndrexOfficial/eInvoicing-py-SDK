# Riga di comando e formato JSON

Il comando `einvoice` lavora sulle fatture da shell: le controlla, ne calcola i totali, genera l'XML e lo
firma. Scrive gli stessi byte che un trasporto spedirebbe, senza bisogno di un'applicazione. Le fatture si
danno in JSON, nella forma descritta [più sotto](#il-formato-json). Il comando arriva col pacchetto
([QUICKSTART.md](QUICKSTART.md#installazione)).

```bash
einvoice --help
python -m einvoice --help   # lo stesso, se il comando non è nel PATH
```

## I comandi

| Comando | Che cosa fa |
|---|---|
| `validate FILE` | Applica le regole del paese del cedente e stampa i totali |
| `check FILE` | Elenca i rilievi che non bloccano: aliquote, regimi, date. Con `--strict` esce con 1 se ce ne sono |
| `totals FILE` | I riepiloghi IVA, in JSON |
| `render FILE` | L'XML (`--standard`, `--country`, `--xrechnung`, `-o`) |
| `normalize FILE` | Riscrive il JSON in forma canonica |
| `parse FILE` | Legge una fattura **ricevuta** e la restituisce in JSON (`--standard`, `-o`) |
| `inspect FILE` | Riepiloga una fattura ricevuta. Esce con 1 se il totale dichiarato contraddice le righe. Un totale che le supera esattamente del bollo dichiarato è il bollo riaddebitato senza una riga: lo scrive, ed esce con 0 |
| `sign FILE.xml` | La firma CAdES, `.p7m` (`--p12`, `--passphrase`, `-o`) |
| `pdf FILE` | La fattura in PDF, da leggere (`--logo`, `--lang`, `-o`). Vuole l'extra `[pdf]` |
| `countries [CODICE]` | I profili dei paesi: formato, rete, obblighi, aliquote (`--tax-id` per controllare un identificativo) |
| `rates PAESE` | Le aliquote IVA e che cosa coprono (`--category` per una sola) |
| `rules PAESE` | Gli altri obblighi: conservazione, soglie, termini, reverse charge |
| `providers [CHIAVE]` | Le piattaforme (`--country`, `--kind`, `--kinds`). Di ognuna l'ambiente di prova con la fonte (`--sandbox`), la guida di configurazione (`--setup`, `--lang`), tutto in JSON (`--json`) |
| `check-provider CHIAVE` | Che cosa farebbe un invio, senza mandare niente ([sotto](#controllare-un-fornitore)) |
| `transports` | I canali registrati |
| `renderers [CHIAVE]` | I formati (`--country`, `--lang`) |
| `locales` | Le lingue delle guide di configurazione |
| `devices [PAESE]` | I regimi di cassa per paese. `--models` per i dispositivi |
| `pos` | Dagli incassi di cassa alla `ModalitaPagamento`. `--terminals` per i terminali |
| `mock [FILE]` | Simula la rete: regole, percorso ed esito per paese (`--scenario`, `--all`, `--b2g`, `--xml`, `--receipts DIR`, `--json`, `--workflows`, `--code`). Esce con 1 se il documento è scartato. Vedi [MOCK.md](MOCK.md) |
| `simulator` | Un fornitore simulato su `127.0.0.1`, coi guasti a richiesta (`--provider`, `--port`, `--scenario`, `--step`, `--log`, `--list`, `--scenarios`). Vedi [SIMULATOR.md](SIMULATOR.md#da-altri-linguaggi) |

`FILE` può essere `-`, per leggere da stdin: così i comandi si mettono in fila. `einvoice COMANDO --help` elenca tutte
le opzioni.

### Codici di uscita

| Codice | Significa |
|---|---|
| `0` | Riuscito |
| `1` | L'input non va: fattura rifiutata, JSON malformato, firma fallita, fornitore con cui non si può inviare |
| `2` | Il comando è scritto male: un'opzione o un comando che non esiste |

In CI un rilievo fiscale resta così distinto da un errore di battitura: con `1` `validate` ha fatto il suo lavoro, con `2`
è sbagliata la pipeline.

### Esempi

```bash
# La fattura passa le regole del paese? Quali sono i totali, quelli che guarda il commercialista?
einvoice validate fattura.json
einvoice totals fattura.json

# Che cosa merita un'occhiata prima di spedire
einvoice check fattura.json

# L'XML che verrebbe trasmesso
einvoice render fattura.json -o IT01234567897_00001.xml
einvoice render fattura-de.json --country DE --xrechnung      # un ente tedesco: UBL con la CIUS XRechnung
einvoice render fattura-fr.json --standard cii -o FR.xml      # un cedente francese: CII, che Chorus Pro scambia

# Una fattura ricevuta: che cosa è arrivato, e se i conti tornano
einvoice inspect ricevuta.xml
einvoice parse ricevuta.xml -o ricevuta.json
einvoice validate ricevuta.json

# La firma
einvoice sign IT01234567897_00001.xml --p12 firma.p12 --passphrase '…'

# Che cosa serve in un paese, e chi lo serve
einvoice countries CH
einvoice countries CH --tax-id "CHE-116.281.710 MWST"         # con la cifra di controllo, dove c'è
einvoice countries DE --tax-id DE136695976
einvoice providers --country CH
einvoice providers --kinds
einvoice providers aruba --setup --lang de                    # le istruzioni per collegarlo
einvoice renderers --country FR --lang fr                     # i formati che la Francia accetta
```

## Controllare un fornitore

`check-provider` dice in che ambiente andrebbe un documento, verso quali indirizzi e quali credenziali
mancano. Dove il fornitore documenta una chiamata di sola lettura, prova anche l'accesso. Non manda mai un
documento.

```bash
einvoice check-provider aruba --environment test          # dove si farebbe una prova, e perché lì
einvoice check-provider aruba --environment simulator
EINVOICE_USERNAME=… EINVOICE_PASSWORD=… einvoice check-provider aruba
einvoice check-provider storecove --credentials storecove.json --confirm-test-credentials
einvoice check-provider edicom --credentials - --sandbox-url https://collaudo.fornitore.example/api < edicom.json
einvoice check-provider aruba --environment production --credentials aruba.json --json
```

| Opzione | Significa |
|---|---|
| `--environment` | `sandbox` (predefinito), `production`, `simulator` o `test`, che sceglie fra il primo e il terzo ([ENVIRONMENTS.md](ENVIRONMENTS.md)) |
| `--credentials FILE` | le credenziali in un oggetto JSON, `-` per stdin |
| `--base-url` | l'indirizzo del tuo account, dove il fornitore ne dà uno a ciascuno |
| `--sandbox-url` | l'indirizzo di prova avuto dal fornitore |
| `--confirm-test-credentials` | le credenziali sono di prova: si dichiara dove l'indirizzo è uno solo e la chiave non si riconosce, o dove `--sandbox-url` è sull'host della produzione |
| `--no-access` | non apre nessuna connessione |
| `--json`, `--lang` | il risultato in JSON, o le frasi in un'altra lingua |

Le credenziali si leggono dal file e dalle variabili `EINVOICE_<NOME>` (`EINVOICE_API_KEY`,
`EINVOICE_USERNAME`…); se ci sono tutti e due vale il file. Sulla riga di comando non si scrivono: le
vedrebbe chiunque elenchi i processi. Il file può avere anche `extra`, con le opzioni dell'adattatore.
L'ambiente si sceglie solo con `--environment`: scritto fra le credenziali è un errore.

Esce con `0` se si può inviare, con `1` altrimenti: serve in CI prima di un rilascio. Da Python è
`await check_provider("aruba", …)`, con gli stessi argomenti di `transport_for_provider`, oppure
`await transport.check()`.

## Il formato JSON

`einvoice.serde` traduce una fattura in JSON e viceversa.

1. **I nomi dei campi sono quelli delle dataclass**: `Invoice.number` è `"number"`, `Party.vat_number` è
   `"vat_number"`. Non c'è una tabella di corrispondenze da consultare.
2. **Gli importi si scrivono come stringhe**, perché `0.1 + 0.2` non fa `0.3` e un centesimo basta per uno scarto. In
   ingresso vanno bene anche i numeri JSON, comodi in un esempio scritto a mano: passano da `Decimal(str(…))` e restano
   esatti.
3. **I codici sono quelli degli standard**: `TD01`, `MP05`, `N2.2`, `RF19`, come nell'XML. Il JSON si legge con accanto la
   documentazione dell'Agenzia delle Entrate.

Un campo omesso ha il valore predefinito della dataclass. La fattura più piccola è questa:

```json
{
  "number": "2026/0001",
  "date": "2026-06-05",
  "seller": {
    "name": "Trattoria da Mario",
    "vat_number": "01234567897",
    "address": {"street": "Via Roma 1", "postcode": "20100", "city": "Milano", "province": "MI"}
  },
  "buyer": {
    "name": "ACME Srl",
    "vat_number": "09876543217",
    "sdi_code": "ABCDEFG",
    "address": {"street": "Via Verdi 9", "postcode": "00100", "city": "Roma", "province": "RM"}
  },
  "lines": [
    {"description": "Cena", "quantity": "1", "unit_price": "100.00", "vat_rate": "22"}
  ]
}
```

### Prezzi con l'IVA inclusa

Una cassa conosce il prezzo al pubblico, FatturaPA e UBL ragionano sull'imponibile. Sulla riga si scrive
`gross_unit_price` al posto di `unit_price`, e lo scorporo è quello di `LineItem.from_gross`:

```json
{"description": "Menu degustazione", "quantity": "2", "gross_unit_price": "55.00", "vat_rate": "10"}
```

Scriverli tutti e due è un errore: vuol dire che chi prepara il file ha due prezzi, e sceglierne uno in silenzio
porterebbe quello sbagliato in fattura.

### Blocchi facoltativi

| Campo | Tipo | Note |
|---|---|---|
| `document_type` | `"TD01"`…`"TD29"` | Predefinito `TD01`. `TD04` e `TD08` sono note di credito, `TD05` e `TD09` di debito: [CORRECTIONS.md](CORRECTIONS.md) |
| `causale` | stringa | |
| `currency` | stringa | Predefinito `"EUR"` |
| `payments[]` | `means`, `amount`, `due_date`, `condition`, `account{iban,bic,…}` | `means` = `MP01`…`MP23` |
| `allowances_charges[]` | `amount`, `is_charge`, `vat_rate`, `reason` | Sconti e maggiorazioni sul documento |
| `lines[].discounts[]` | gli stessi, più `percent` | Sconti di riga. `amount` è sul totale della riga, `percent` dice da quale percentuale viene |
| `withholdings[]` | `amount`, `rate`, `kind`, `reason` | Ritenuta d'acconto |
| `funds[]` | `kind` (`TC01`…), `rate`, `amount`, `vat_rate` | Cassa previdenziale |
| `stamp_duty` | importo | Bollo virtuale, per esempio `"2.00"` |
| `references[]` | `kind` (`order`, `contract`, `ddt`, `invoice`), `doc_id`, `date` | Documenti collegati |
| `attachments[]` | `filename`, `content_base64`, `mime` | |
| `split_payment` | booleano | Scissione dei pagamenti |
| `exigibility` | `"I"`, `"D"`, `"S"` | Esigibilità dell'IVA |
| `art73`, `rounding`, `buyer_reference`, `payment_terms_note` | | |

Una riga accetta anche `unit_of_measure` (`PZ`, `KG`…: in UBL e CII diventa il codice UN/ECE), `nature`
(`N1`…`N7.x`, obbligatoria in Italia con aliquota 0), `article_code`, `article_codes[]` (`kind` e `value`:
EAN, PRODUTTORE, OE…), `period_start`, `period_end`, `exemption_reason` e `category`, la categoria
merceologica che serve solo ai rilievi di `check` ([TAXES.md](TAXES.md)).

### Errori

Il messaggio dice il percorso del campo, e non ripete un valore che potrebbe essere un dato personale:

```text
errore: lines[0].unit_price: Importo non valido: un testo di 5 caratteri
errore: date: data non valida ('05/06/2026'), attesa YYYY-MM-DD
errore: document_type: 'TD99' non valido. Ammessi: TD01, TD02, …
```

### Andata e ritorno

`invoice_to_json` e `invoice_from_json` non perdono niente di ciò che i renderer leggono; gli allegati
passano in base64. `einvoice normalize` dà la forma canonica: due file equivalenti scritti in modo diverso
diventano uguali, e si possono confrontare. Serve anche per i dati di una prova di regressione.

```python
from einvoice import invoice_from_json, invoice_to_json

restored = invoice_from_json(invoice_to_json(invoice))
assert restored.total_document() == invoice.total_document()
```
