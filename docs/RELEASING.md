# Rilasciare una versione

Per chi mantiene il pacchetto. Il rilascio è un tag: da lì
[`release.yml`](../.github/workflows/release.yml) lancia la CI, costruisce i due archivi, li
controlla e li allega al rilascio di GitHub. Il repository è privato, quindi li vede solo chi ha
accesso, e su PyPI non va niente. Ai prodotti il pacchetto arriva con una consegna
([DISTRIBUTION.md](DISTRIBUTION.md)). Il flusso non è mai stato eseguito (26/12/2026). Che cosa serve
prima di vendere il pacchetto è in [GO-TO-MARKET.md](GO-TO-MARKET.md).

## I passi

### 1. Prima del tag

```bash
pytest -q && ruff check . && mypy
python scripts/public_api.py --write           # la fotografia dell'API pubblica
python scripts/providers_table.py --write      # docs/PROVIDERS.md
python scripts/countries_table.py --write      # docs/COUNTRIES.md
python scripts/reference_dates.py --providers  # l'età dei dati
python scripts/vat_rates.py                    # le aliquote contro TEDB (usa la rete)
uv lock --check
```

- Il confronto con la versione prima dice che cosa si rompe, e **deve rispondere «niente»**
  ([STABILITY.md](STABILITY.md#la-regola)). La fotografia della 0.12.1 è in
  `tests/data/public_api_0.12.1.txt`, quelle dopo si leggono dal tag:

  ```bash
  git show 0.13.0:tests/public_api.txt > /tmp/before.txt
  python scripts/public_api.py --against /tmp/before.txt
  ```
- `tests/test_upgrade_from_0_12.py` rifà le chiamate della 0.12.1 vera e confronta: dopo un rilascio si
  aggiungono le misure della versione uscita.
- La versione sta in due posti: `pyproject.toml` e `einvoice.__version__`.
- La prima voce di `CHANGELOG.md` è questa versione, con il giorno del rilascio.
- `python scripts/release_check.py --tag 0.13.0` controlla gli ultimi due punti.

### 2. Il tag

```bash
git tag 0.13.0
git push origin 0.13.0
```

Senza «v». Il flusso costruisce sdist e wheel, li passa a `twine check --strict` e a
`release_check.py --dist` (moduli tutti presenti, nessuna chiave, nessun file emesso) e apre il
rilascio con i due archivi e la voce del registro.

**Un tag uscito non si sposta.** Chi usa il pacchetto dipende dal tag, e un tag spostato
cambia le fatture che emette. Un errore si corregge con una versione nuova.

### 3. Consegnare ai prodotti

```bash
python scripts/vendor.py ../../GymOS/backend ../../TableOS/backend ../../RebOS/backend
```

- Ogni applicazione alza la sua versione da sé, e fa girare la **propria** suite prima di
  metterla in produzione: quella verde qui non prova che un'applicazione funzioni ancora.
- Una correzione di sicurezza va consegnata subito a tutti: finché non arriva, il prodotto ha ancora
  la falla ([SECURITY.md](../SECURITY.md)).
- `vendor.py --check` dice quali prodotti hanno la versione di adesso.

## Se un giorno tornasse pubblico

Oggi no: il classificatore `Private :: Do Not Upload` fa rifiutare il pacchetto a PyPI, e
`release_check.py` è rosso senza quella riga. Se la scelta cambia servono, in quest'ordine:

1. **Un nome.** Su PyPI [`einvoice`](https://pypi.org/project/einvoice/) è di un altro progetto
   (0.0.1, 10 dicembre 2023) che installa un modulo con lo stesso nome. Letti il 26 dicembre 2026:

   | Nome | Su PyPI |
   |---|---|
   | `einvoice`, `einvoicing`, `einvoicekit`, `fatturapa`, `eu-einvoice` | presi |
   | `einvoice-sdk`, `einvoicing-sdk`, `einvoice-eu`, `einvoice-py`, `pyeinvoice`, `einvoice-europe` | liberi |

   L'import resterebbe `einvoice`. PyPI può rifiutare un nome troppo simile a uno esistente, e lo dice
   solo alla creazione.
2. Via il classificatore, `name` in `pyproject.toml`, i messaggi `pip install einvoice[…]` in `src/` e i
   comandi nei documenti. Chi installa dal repository cambia il nome nel requisito.
3. Un [*trusted publisher*](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
   su PyPI, che riconosce il flusso di GitHub senza un token da conservare, e un ambiente protetto con
   un revisore.

## Una volta sola, sul repository

In «Settings»:

- **Visibilità privata**, nell'ordine di [DISTRIBUTION.md](DISTRIBUTION.md#rendere-privato-il-repository);
- «Advanced Security»: avvisi e aggiornamenti di Dependabot, che legge `.github/dependabot.yml`;
- *secret scanning* e *code scanning*, se l'account ha GitHub Secret Protection e Code Security: in un
  repository privato [si comprano](https://docs.github.com/en/get-started/learning-about-github/about-github-advanced-security);
- **regole su `main` e sui tag** `*.*.*`: CI verde prima di unire, nessuno sposta o cancella un tag. Nei
  repository privati servono [Pro o Team](https://docs.github.com/en/get-started/learning-about-github/githubs-plans).

In «Issues», «Labels», le quattro etichette dei modelli: `documento`, `difetto`, `dati`,
`richiesta`. Finché non esistono, GitHub apre la segnalazione senza etichetta.

## Che cosa rileggere, e quando

`audit.yml` gira ogni lunedì: diventa rosso per una vulnerabilità nota, un'aliquota diversa da
TEDB, un dato riletto più di un anno fa o un tasso di mora che manca da oltre 90 giorni. Il
resto si guarda a mano.

Una vulnerabilità che il pacchetto non raggiunge si ignora con `--ignore-vuln` in `audit.yml` e si
spiega in [SECURITY.md](../SECURITY.md#avvisi-aperti-sulle-dipendenze). Quando esce la correzione si
toglie da tutti e due.

### A gennaio

| Che cosa | Dove si corregge | Fonte |
|---|---|---|
| **Tasso BCE del primo semestre** (mora fra imprese) | `ECB_REFERENCE_RATES` e `RATE_SOURCES` in `src/einvoice/_interest.py` | comunicato del Ministero dell'economia in Gazzetta Ufficiale. È uscito il 16/01/2024, il 17/03/2025 e il 20/01/2026 |
| **Saggio legale** dell'anno | `LEGAL_INTEREST_RATES`, stesso file | decreto entro il 15 dicembre: il 2027 c'è già (3,40%) |
| **Legge di bilancio** e **milleproroghe**: aliquote, soglie, bollo, reverse charge a tempo | `rates.py`, `countries.py`, `stamp_duty.py`, [TAXES.md](TAXES.md#dal-1-gennaio-2027) | Gazzetta Ufficiale, 28-31 dicembre |
| **Aliquote** degli altri paesi | `rates.py` | `python scripts/vat_rates.py --categories`; Svizzera e Regno Unito a mano |
| **Obblighi** che partono o slittano il 1° gennaio | `countries.py`, poi `scripts/countries_table.py --write` | il calendario di [COUNTRIES.md](COUNTRIES.md#il-calendario) |
| **Specifiche** FatturaPA, SdI, Peppol, Factur-X, KSeF | `formats/`, `tests/schemas/` | [COVERAGE.md](COVERAGE.md) |

Finché il tasso BCE non è in tabella, `late_interest` si ferma con un errore che dice che cosa
manca. Chi usa il pacchetto va avanti con `published_rates=` o `stop_at_last_rate=True`
([PAYMENTS.md](PAYMENTS.md)). **Per il primo semestre 2027** la BCE ha portato il tasso al
2,90% dal 23 dicembre 2026
([tassi ufficiali](https://www.ecb.europa.eu/stats/policy_and_exchange_rates/key_ecb_interest_rates/html/index.en.html)):
si aggiunge quando il comunicato lo conferma.

Per gennaio 2027 ci sono anche:

- il reverse charge su telefoni, tablet, console, energia, che scade il 31/12/2026 se il
  milleproroghe non lo proroga;
- il regolamento polacco sui token KSeF ([KSEF.md](KSEF.md#lo-stato-delle-regole-26122026));
- la data portoghese per le piccole imprese, e quella greca della seconda fase;
- l'11 gennaio, SdI con le specifiche 1.10: il pacchetto cambia schema da solo
  ([FATTURAPA.md](FATTURAPA.md#versioni-delle-specifiche-123-e-124-0120)).

### A luglio

Il tasso BCE del secondo semestre, uscito fra il 14 e il 29 luglio negli ultimi tre anni, e
le aliquote che cambiano a metà anno.

### Come si corregge un dato

Si legge la fonte ufficiale, si cambia il valore, si aggiunge la fonte accanto, si sposta la
data `*_VERIFIED_AS_OF` del gruppo **solo dopo averlo riletto tutto**, e si scrive una prova
che era rossa prima. Un dato che non si riesce a verificare resta com'è, e lo si dice.
