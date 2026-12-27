# Sicurezza

## Segnalare una falla

**Chi ha accesso al repository** apre una [segnalazione](https://github.com/AndrexOfficial/eInvoicing-py-SDK/issues/new/choose)
con «falla di sicurezza» nel titolo. Il repository è privato: la vede solo chi ci lavora. Se
tornasse pubblico i dettagli non ci andrebbero più, e si userebbe «Report a vulnerability» nella
scheda «Security», che GitHub offre
[ai repository pubblici](https://docs.github.com/en/code-security/security-advisories/working-with-repository-security-advisories/configuring-private-vulnerability-reporting-for-a-repository).

**Chi usa un prodotto** che contiene il pacchetto la dice a chi glielo fornisce.

Aiuta avere:

- la versione del pacchetto e di Python, e il formato o il fornitore coinvolto;
- il programma più corto che mostra il problema;
- che cosa riesce a fare chi lo sfrutta.

Mai fatture vere, partite IVA di clienti, chiavi, certificati o password, nemmeno in una
segnalazione privata. Si prova nel simulatore ([docs/SIMULATOR.md](docs/SIMULATOR.md)): non serve un
fornitore vero, e senza il suo permesso non lo si attacca.

La risposta arriva sulla segnalazione. La correzione esce in una versione nuova, il registro la
descrive sotto «Sicurezza», e **ogni prodotto la riceve con una consegna**
([docs/DISTRIBUTION.md](docs/DISTRIBUTION.md)): finché non arriva, il prodotto ha ancora la falla.

**Una fattura sbagliata o scartata** che non dipende da un attacco è un difetto normale: si usa
il modello «Documento scartato o sbagliato» fra le segnalazioni.

## Versioni sostenute

| Versione | Correzioni di sicurezza |
|---|---|
| 0.13.x | sì |
| precedenti | no: si aggiorna. Il codice scritto per la 0.12 gira com'è, e ciò che cambia è nel [CHANGELOG](CHANGELOG.md) |

Prima della 1.0 si corregge solo l'ultima versione minore. Le versioni di Python sono in
[docs/STABILITY.md](docs/STABILITY.md#versioni-di-python).

## Che cosa protegge il pacchetto

| Rischio | Che cosa fa |
|---|---|
| XML ostile | rifiuta entità, DTD esterne, documenti troppo profondi o con troppi marcatori; niente rete durante la lettura ([limiti](docs/PERFORMANCE.md#i-limiti-sui-file-ricevuti)) |
| `.p7m` ostile | limiti sulle buste annidate e sui pezzi del contenuto |
| Firma XAdES spostata su un altro contenuto | `verify_xades` accetta solo una firma che copre il documento intero |
| Nome di un allegato usato come percorso | `Attachment.safe_filename`; nomi dei file controllati prima di scrivere |
| Comandi nascosti nei testi di uno scontrino | i caratteri di controllo non arrivano alla stampante |
| Credenziali in chiaro | senza TLS un trasporto non parte; i redirect non si seguono |
| Segreti nei log e negli errori | `repr`, errori ed eventi mascherano chiavi e password; i messaggi non riportano i dati delle persone (la descrizione di una riga di DDT senza prezzo sì: chi deve prezzarla la riconosce da quella) |
| Notifica falsa | `verify_webhook` verifica la firma sul corpo in byte, in tempo costante, dove il fornitore firma |
| Una prova che diventa una fattura vera | la produzione si chiede per nome; `EINVOICE_ENVIRONMENT` e `EINVOICE_BLOCK_PRODUCTION` la fermano per tutto il processo ([ambienti](docs/ENVIRONMENTS.md)) |
| Dipendenze | il nucleo non ne ha. Quelle degli extra si controllano ogni settimana con `pip-audit` |

Il pacchetto non raccoglie dati e non chiama nessuno da sé: ogni connessione parte da un
trasporto o da un caricamento chiesto da chi lo usa.

### Avvisi aperti sulle dipendenze

Uno strumento che controlla le dipendenze può segnalare questi, che il pacchetto non raggiunge:

| Avviso | Dove | Perché non riguarda chi usa `einvoice` | Letto il |
|---|---|---|---|
| [GHSA-rr9w-vmjp-9cg9](https://osv.dev/vulnerability/GHSA-rr9w-vmjp-9cg9) (CVE-2026-137940) | Pillow 13.0.0, installato da `reportlab` con l'extra `pdf` | è in `PIL.ImageMath`, che né il pacchetto né `reportlab` chiamano. Una versione corretta non c'è ancora | 26/12/2026 |

## Che cosa resta a chi lo usa

- **Le credenziali**: un archivio di segreti, una per emittente e per ambiente, con la loro
  scadenza. Mai nel codice.
- **Il peso dei file**: il limite si mette prima di leggerli.
- **Il logo e il font di un PDF**: `PdfBranding.logo` e `font_path` accettano un percorso, che viene
  aperto. Da chi non è fidato si accettano i byte dell'immagine, mai un percorso.
- **La firma dei `.p7m` ricevuti**: `extract_p7m` apre la busta e **non** verifica chi
  ha firmato.
- **Le notifiche di un fornitore che non firma**: sono un avviso, lo stato si rilegge.
- **Chi può fare che cosa** nell'applicazione, il database, le copie, la conservazione a norma.
- **Gli aggiornamenti**: un file consegnato, o un tag preciso, non riceve correzioni finché non lo si
  cambia.

La lista completa prima di accendere la produzione è in
[docs/PRODUCTION.md](docs/PRODUCTION.md).

## Che cosa è una falla, qui

Lo è ciò che permette a un documento, a una notifica o a una risposta che arrivano da fuori di
eseguire codice, leggere o scrivere file, consumare risorse senza limite, far uscire un segreto,
cambiare l'esito o il destinatario di una fattura; e ciò che manda in produzione un documento
chiesto in prova.

Non lo sono: un file che il pacchetto rifiuta con un errore, una regola fiscale interpretata in un
altro modo, un difetto di un servizio esterno, il simulatore esposto in rete con `--host` (è uno
strumento di prova: se non glielo si chiede, ascolta solo sulla macchina).
