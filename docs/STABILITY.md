# Stabilità

Che cosa si può usare contando che resti, che cosa può cambiare, come lo si viene a sapere.

## Che cosa è pubblico

| Pubblico | Esempio |
|---|---|
| i nomi di `einvoice.__all__` | `from einvoice import Invoice, get_renderer` |
| i moduli senza `_` nel nome, con i nomi del loro `__all__` | `from einvoice.formats.base import InvoiceRenderer` |
| le firme: nomi, ordine e valori predefiniti degli argomenti | `NumberFormat(pattern, prefix)` |
| i campi delle dataclass, nell'ordine del costruttore | `Address(street, postcode, city)` |
| i valori delle enumerazioni | `VatNature.EXEMPT == "N4"` |
| i codici degli avvisi | `Advisory.code == "deferred_late"` |
| le classi d'errore e i loro attributi | `except ValidationError` |
| il comando `einvoice`: sottocomandi e opzioni | `einvoice render --standard ubl` |
| il JSON di `invoice_to_dict` e delle funzioni sorelle | un documento salvato in un database |

Tutto è elencato in [`tests/public_api.txt`](../tests/public_api.txt), che si aggiorna insieme
al codice.

Non è pubblico, e può cambiare in ogni versione:

- ciò che comincia con `_`, e i moduli dentro `einvoice.simulator`, `einvoice.mock` e
  `einvoice.transport.presets`: si importano dal pacchetto, non dal file che c'è sotto;
- il testo di errori, avvisi e log. Le decisioni si prendono sui codici e sulle classi;
- gli spazi, i commenti e l'ordine degli elementi facoltativi in un XML, e l'impaginazione
  dei PDF. Un documento già emesso si conserva, non si rigenera;
- `SubmissionResult.raw` e `TransportStatus.raw`: sono la risposta del fornitore com'è.

## La regola

**Ciò che c'è resta.** Si migliora e si affianca, non si toglie. Un prodotto che passa alla versione
nuova non cambia codice: trova gli stessi nomi, gli stessi argomenti con gli stessi valori predefiniti,
le stesse chiamate ai fornitori e le stesse parole negli esiti.

Una regola nuova che cambierebbe un comportamento **si chiede per nome**. La 0.13.0 ha aggiunto così gli
ambienti: chi scrive `environment=` ha le regole nuove, chi scrive `sandbox=` come prima ritrova la 0.12
([ENVIRONMENTS.md](ENVIRONMENTS.md#con-sandbox-come-nella-012)).

Un risultato può cambiare per tre motivi soltanto, e il registro li elenca a ogni versione:

- **il documento sarebbe sbagliato o scartato**: una norma nuova, un'aliquota, un totale che non torna;
- **l'operazione non è mai riuscita**: un indirizzo o un campo che quel fornitore non ha;
- **c'è un rischio**: un file ostile, un segreto in un messaggio, un invio che partirebbe due volte.

La prova è `tests/test_upgrade_from_0_12.py`. Rifà sul codice di adesso ciò che è stato misurato sulla
0.12.1 vera, con tutti i preset: nomi, firme, costruzione, richieste che partono, parole degli esiti.

## Numeri di versione

`MAGGIORE.MINORE.CORREZIONE`, secondo [Semantic Versioning](https://semver.org/lang/it/).

| Versione | Che cosa porta | Si aggiorna |
|---|---|---|
| correzione (`0.13.1`) | difetti corretti, dati normativi corretti | senza cambiare codice |
| minore (`0.14.0`) | funzioni nuove, norme nuove | leggendo il registro delle modifiche |
| maggiore (`1.0.0`) | la conferma che l'API ha retto a lungo | come una minore |

La regola vale anche prima della 1.0. Si dipende comunque da **una versione precisa**, e si aggiorna
quando lo si è deciso, perché un documento fiscale non cambi fra una costruzione e l'altra. Un prodotto
tiene il file che gli è stato consegnato ([DISTRIBUTION.md](DISTRIBUTION.md)); chi ha accesso al
repository può indicare il tag:

```toml
dependencies = ["einvoice @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"]
```

Un ramo (`@main`) cambierebbe i documenti emessi da un giorno all'altro. Un tag già uscito non si sposta
mai.

**Una correzione fiscale non aspetta.** Quando un documento uscirebbe sbagliato o verrebbe
scartato, la versione successiva lo corregge o lo ferma con un `ValidationError`, anche se
prima passava. Il registro delle modifiche lo dice.

## Dati normativi

Aliquote, soglie, obblighi, codici e indirizzi seguono le norme e i fornitori: possono
cambiare in una versione minore o di correzione. Ogni gruppo ha la data dell'ultima verifica
(`RATES_VERIFIED_AS_OF`, `MANDATES_VERIFIED_AS_OF`…) e la CI diventa rossa quando una data ha
più di un anno.

Per un documento vale la sua data. Una fattura del 2026 riletta nel 2028 usa le regole del
2026, dove il pacchetto le conosce.

## Quando c'è un modo migliore

Il modo nuovo affianca il vecchio, che continua a funzionare. Quando il vecchio può ingannare chi lo usa,
emette un avviso di Python che dice che cosa scrivere. Il primo è `SandboxNotApplied`: `sandbox=True` con
un fornitore che non ha un ambiente di prova manda documenti veri, come nella 0.12, e adesso lo dice. Un
avviso non porta una data: il modo vecchio non sparisce.

Chi vuole che nella propria suite diventi un errore:

```toml
[tool.pytest.ini_options]
filterwarnings = ["error::einvoice.SandboxNotApplied"]
```

## Documenti salvati

Un JSON scritto dalla 0.12.1 o da una versione successiva si rilegge con tutte quelle dopo,
con gli stessi totali. Le prove sono in `tests/test_saved_json.py`, su file scritti dalle
versioni di allora.

Al contrario no: una versione vecchia ignora i campi che non conosce, e riscrivendo il
documento li perde. Prima di tornare indietro di versione si controlla che cosa è stato
salvato intanto.

## Versioni di Python

Sostenute sono le versioni provate in CI: **3.11, 3.12, 3.13, 3.14 e 3.15**. Una versione nuova
entra quando la suite passa con tutti gli extra. Una vecchia esce, in una versione minore, dopo
la [fine del sostegno di Python](https://devguide.python.org/versions/) (letta il 26/12/2026):

| Python | Fine del sostegno |
|---|---|
| 3.11 | ottobre 2027 |
| 3.12 | ottobre 2028 |
| 3.13 | ottobre 2029 |
| 3.14 | ottobre 2030 |
| 3.15 | ottobre 2031 |

Il nucleo non ha dipendenze. Quelle degli extra hanno una versione minima, che sale in una
versione minore o, per una falla di sicurezza, in una di correzione.

## Sperimentale

| Che cosa | Che cosa può cambiare |
|---|---|
| `einvoice.simulator` | nomi e argomenti, in una versione minore, finché resta in questa tabella |
| gli scenari di `einvoice.mock` | gli esiti seguono i controlli ufficiali di SdI; i nomi restano |
| i trasporti mai provati con il servizio vero | indirizzi, campi e stati, quando un contratto permette di provarli. [PROVIDERS.md](PROVIDERS.md) dice quali sono |

## Per chi mantiene il pacchetto

```bash
python scripts/public_api.py --check            # l'API è quella fotografata?
python scripts/public_api.py --write            # registra un cambiamento voluto
python scripts/public_api.py --against tests/data/public_api_0.12.1.txt   # deve dire «niente si rompe»
git show 0.13.0:tests/public_api.txt > /tmp/before.txt
python scripts/public_api.py --against /tmp/before.txt                    # e rispetto alla 0.13.0
```

La prova `tests/test_public_api.py` è rossa finché la fotografia e il codice non coincidono.
Chi cambia l'API riscrive la fotografia nella stessa modifica. Se `--against` trova qualcosa, la modifica
si rifà: il nome di prima resta accanto a quello nuovo.

Le firme crescono in coda: un argomento nuovo ha un valore predefinito ed è solo per nome, un
campo nuovo di una dataclass va dopo quelli che ci sono.
