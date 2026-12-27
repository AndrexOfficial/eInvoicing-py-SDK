# Un repository privato, più prodotti che lo usano

Il pacchetto sta in un repository privato. GymOS, TableOS e RebOS non gli chiedono niente quando si
installano: ognuno tiene nel **proprio** repository il file della versione che ha scelto. Computer,
CI e Railway lo trovano già lì, senza una credenziale.

## Consegnare una versione

Dalla cartella di questo repository, con accanto quelle dei prodotti:

```bash
python scripts/vendor.py ../../GymOS/backend ../../TableOS/backend ../../RebOS/backend
```

Il comando costruisce il wheel dai sorgenti di adesso, lo copia in `vendor/`, toglie quello di prima
e aggiorna `pyproject.toml`. Poi elenca ciò che resta da fare in ogni progetto:

```bash
uv lock                     # solo dove c'è un uv.lock
uv pip install --python .venv/bin/python --reinstall-package einvoice -e ".[dev]"
pytest                      # le prove del prodotto, non quelle del pacchetto
git add backend/vendor backend/pyproject.toml backend/uv.lock
```

Si consegna quando lo si decide, un prodotto alla volta se serve: gli altri restano sulla loro
versione.

| Comando | Che cosa fa |
|---|---|
| `vendor.py CARTELLA…` | consegna i sorgenti di adesso |
| `vendor.py --check CARTELLA…` | non cambia niente: dice se file, impronta, lock e sorgenti tornano, ed esce con 1 se no |
| `vendor.py --wheel FILE CARTELLA…` | consegna un wheel già costruito, per esempio quello di un rilascio |

Gli stessi sorgenti danno lo stesso file, byte per byte, con lo stesso setuptools: la data dentro il
wheel è quella del registro delle modifiche. Per consegnare una versione rilasciata si parte dal tag,
o dal file che il rilascio ha allegato:

```bash
gh release download 0.13.0 --pattern "*.whl" --dir /tmp/einvoice
python scripts/vendor.py --wheel /tmp/einvoice/einvoice-0.13.0-py3-none-any.whl ../../GymOS/backend
```

## Che cosa c'è nel prodotto

```
backend/
  pyproject.toml
  vendor/einvoice-0.13.0-py3-none-any.whl
```

```toml
dependencies = [
    "einvoice[pdf] @ {root:uri}/vendor/einvoice-0.13.0-py3-none-any.whl#sha256=…",
]

[tool.hatch.metadata]
allow-direct-references = true

[tool.uv.sources]
einvoice = { path = "vendor/einvoice-0.13.0-py3-none-any.whl" }
```

- **`{root:uri}`** è la cartella del progetto. La scrive [hatchling](https://hatch.pypa.io/latest/config/dependency/#local)
  durante la costruzione, quindi il prodotto deve usare quello.
- **`#sha256=`** è l'impronta del file: `pip` si ferma se il file non è quello. `uv` la controlla dal
  lock.
- **`[tool.uv.sources]`** serve a `uv lock`: senza, il lock avrebbe un percorso valido su una macchina
  sola.
- Se il file manca l'installazione fallisce, e **non lo cerca altrove**. Su PyPI il nome `einvoice` è
  di un altro progetto: un requisito come `einvoice==0.13.0` si affiderebbe a chi possiede quel nome.
- Il file è un archivio costruito, e nel prodotto nessuno lo modifica: una correzione si fa qui e arriva
  con una consegna. Prima della 0.4 i prodotti tenevano una copia dei **sorgenti**, e le copie erano
  diventate diverse fra loro. La prova qui sotto esiste per questo.

Un Dockerfile che installa prima di copiare il codice deve copiare anche `vendor/`:

```dockerfile
COPY backend/pyproject.toml ./
COPY backend/vendor/ ./vendor/
RUN pip install .
```

`git` nell'immagine non serve più.

**Una prova nel prodotto** confronta il pacchetto installato con il file consegnato. Senza, chi
sviluppa sulla cartella di questo repository vede verdi delle prove che in CI girano su altro codice.
Nei tre prodotti è `tests/test_sdk_pin_matches_env.py`.

### Provare una modifica prima di consegnarla

```bash
uv pip install --python .venv/bin/python -e ../../Frameworks/eInvoicing-Python
```

La prova qui sopra diventa rossa finché non si consegna, ed è il suo lavoro. Per tornare indietro si
ripete l'installazione del progetto.

## Perché un file, e non una credenziale

| Strada | Che cosa chiede | Perché no |
|---|---|---|
| **Il wheel nel prodotto** | ricordarsi di consegnare | scelta fatta: circa 1,2 MB per versione nel repository del prodotto |
| Token di sola lettura | un segreto in ogni repository, su Railway e in ogni immagine | scade o resta valido per sempre. In un Dockerfile passa come `ARG`, che [Docker sconsiglia](https://docs.docker.com/reference/dockerfile/#arg): il valore si legge nella storia dell'immagine |
| Chiave di distribuzione SSH | una chiave privata dentro la costruzione | vale per un repository solo e di solito [non ha una password](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys): chi la copia legge tutto |
| Registro privato di pacchetti | un servizio in più, con le sue credenziali | [GitHub Packages](https://docs.github.com/en/packages/learn-github-packages/introduction-to-github-packages) non ne ha uno per Python. Conviene quando i prodotti diventano molti |
| Sottomodulo git | l'accesso al repository da CI e Railway | stesso problema del token, e i sorgenti finiscono nel prodotto |

Chi ha accesso al repository installa anche dal tag, con le proprie credenziali di git
(`gh auth setup-git`, o una chiave SSH):

```bash
pip install "einvoice @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"
```

Va bene su un computer. Per la CI e per Railway no: lì le credenziali non ci sono.

## Rendere privato il repository

**L'ordine conta.** Finché su `main` di un prodotto c'è un requisito `git+https://…`, ogni nuova
costruzione cerca il repository pubblico: chiuderlo prima ferma la CI e i rilasci di quel prodotto. Ciò
che è già acceso continua a girare.

1. Controllare che i repository dei prodotti siano **privati**: dentro ci sarà il pacchetto intero.
2. Consegnare il file ai prodotti, committare, e aspettare che CI e rilascio siano verdi su tutti.
3. Su GitHub: repository › *Settings* › *Danger Zone* › *Change repository visibility* › *Private*
   ([guida](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility)).
4. Controllare da fuori, senza credenziali: la risposta deve essere 404.

   ```bash
   curl -s -o /dev/null -w "%{http_code}\n" https://github.com/AndrexOfficial/eInvoicing-py-SDK
   ```
5. Rilanciare la CI di un prodotto: deve restare verde.
6. Solo adesso mandare qui i commit e il tag della versione nuova: così non è mai stata pubblica.

Che cosa cambia, letto sulle pagine di GitHub il 26 dicembre 2026:

| Che cosa | Dopo |
|---|---|
| Versioni già uscite | chi le ha scaricate le tiene, con la licenza MIT che avevano |
| Copie (*fork*) pubbliche | restano pubbliche, staccate da questo repository |
| Stelle e osservatori | si azzerano |
| GitHub Actions | non è più gratuito senza limiti: 12 $ al mese inclusi con il piano gratuito, 18 $ con Pro, a 0,006 $ al minuto su Linux ([costi](https://docs.github.com/en/billing/concepts/product-billing/github-actions)). Li dividono **tutti** i repository privati dell'account, e senza un metodo di pagamento, finiti quelli, i flussi si fermano |
| *Code scanning* | non disponibile senza GitHub Code Security |
| Segnalazione privata delle falle | è per i [repository pubblici](https://docs.github.com/en/code-security/security-advisories/working-with-repository-security-advisories/configuring-private-vulnerability-reporting-for-a-repository): qui si usa una segnalazione normale, che vede solo chi ha accesso |
| Avvisi di Dependabot | restano |
| Regole sui rami e revisori obbligatori | nei repository privati servono Pro o Team ([piani](https://docs.github.com/en/get-started/learning-about-github/githubs-plans)) |

Per i minuti, `ci.yml` su `main` fa 6 lavori invece di 14: le due versioni di Python dei prodotti, il
nucleo, i controlli statici, le date e la costruzione. Il giro intero parte su una richiesta di modifica,
sul tag e a mano.

### Un prodotto torna a un commit vecchio

Un commit di prima ha ancora il requisito `git+https://…`, e con il repository chiuso non si costruisce.
Si consegna a quel commit il file della sua versione:

```bash
git worktree add /tmp/einvoice-0.12.1 0.12.1
uv build --wheel --out-dir /tmp/wheel /tmp/einvoice-0.12.1
python scripts/vendor.py --wheel /tmp/wheel/einvoice-0.12.1-py3-none-any.whl ../../GymOS/backend
```

## Dove può uscire

- **Il wheel contiene tutti i sorgenti.** Chi riceve il codice di un prodotto riceve anche il pacchetto.
- Le immagini Docker dei prodotti lo hanno installato: stanno in un registro privato.
- `Private :: Do Not Upload` in `pyproject.toml` fa
  [rifiutare il pacchetto a PyPI](https://packaging.python.org/en/latest/guides/writing-pyproject-toml/#classifiers).
  `scripts/release_check.py` è rosso se la riga sparisce.
- I collegamenti a questi documenti, nei prodotti e nei messaggi, si aprono solo per chi ha accesso.

## Errori comuni

| Sintomo | Perché | Che cosa fare |
|---|---|---|
| `No such file or directory: '…/vendor/einvoice-….whl'` | il file non è nel repository, o il Dockerfile non lo copia prima di installare | `git add backend/vendor`; `COPY backend/vendor/ ./vendor/` |
| `Expected sha256 … Got …` | il file è cambiato e il requisito no | consegnare di nuovo |
| `cannot be a direct reference` | manca `allow-direct-references` | aggiungere le due righe `[tool.hatch.metadata]` |
| In locale va, in CI manca il file | una regola di `.gitignore` | `vendor.py --check` lo dice |
| Il controllo sui file grandi ferma il commit | il wheel supera 1 MB | un'eccezione per `backend/vendor/` in `.pre-commit-config.yaml` |
| Dopo una consegna della **stessa** versione si usa ancora il codice di prima | l'installatore vede la stessa versione | `--reinstall-package einvoice` |
| `ImportError: cannot import name 'Invoice' from 'einvoice'` | è installato l'altro progetto di PyPI | `uv pip uninstall einvoice`, poi l'installazione del prodotto |
