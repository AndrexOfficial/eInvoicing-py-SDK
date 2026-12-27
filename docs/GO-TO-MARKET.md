# Portare il pacchetto sul mercato

Per chi possiede il progetto: a chi serve, contro che cosa si confronta, che cosa manca prima di
farsi pagare. Le fonti sono state lette il 26 dicembre 2026. Il repository è privato
([DISTRIBUTION.md](DISTRIBUTION.md)), quindi questa pagina la legge solo chi ci lavora.

## In breve

- **Il prodotto c'è, la prova dal vivo no.** Il pacchetto scrive, legge e manda documenti che passano
  le regole ufficiali. Nessun documento è mai arrivato a un'autorità o a un fornitore
  ([COVERAGE.md](COVERAGE.md)). È la prima cosa da fare. Per cominciare basta un account di prova,
  che alcuni intermediari danno con la sola registrazione ([PROVIDERS.md](PROVIDERS.md)).
- **La prima decisione è che cosa si vende.** Fino alla 0.12.1 il codice è uscito con la licenza MIT, e
  quelle versioni restano di chi le ha. Dalla 0.13.0 il repository è privato: si può vendere anche il
  pacchetto, dopo averne scelto la [licenza](#licenza-e-modelli).
- **Farsi pagare cambia gli obblighi** di chi fornisce il software. Serve un avvocato prima del primo
  contratto.

## A chi serve

| Chi | Che cosa risolve |
|---|---|
| chi sviluppa in Python gestionali, casse, negozi online per clienti italiani | FatturaPA con il ciclo intorno: DDT e differita, note di credito, ricevute di SdI, registri, scontrini, scadenze |
| chi vende lo stesso programma in più paesi | un modello solo, con FatturaPA, UBL, CII, FA(3), Facturae e VERI\*FACTU |
| chi integra per conto di altri e trova ogni volta un intermediario diverso | cambia la configurazione e resta il codice: [PROVIDERS.md](PROVIDERS.md) dice quali sono pronti |
| chi deve provare senza un account e senza rischi | il simulatore, e la produzione che si chiede per nome |

Non serve a chi cerca un'applicazione pronta, a chi non ha uno sviluppatore, e a chi fattura in un
solo paese già coperto bene da un progetto dedicato.

## Che cosa lo distingue

Ogni frase si può controllare nel repository. Sono queste da usare in una presentazione, con una
dimostrazione al posto del collegamento: chi è fuori non lo apre.

| Che cosa si può dire | Dove si vede |
|---|---|
| il nucleo non ha dipendenze | il lavoro `core-without-extras` in `.github/workflows/ci.yml` |
| i formati nazionali passano gli schemi ufficiali a ogni modifica | `tests/schemas/`, [COVERAGE.md](COVERAGE.md#come-è-stato-verificato) |
| una prova non diventa una fattura vera | [ENVIRONMENTS.md](ENVIRONMENTS.md#che-cosa-ferma-una-richiesta) |
| un invio dall'esito incerto non parte due volte | [TRANSPORT.md](TRANSPORT.md#riprendere-un-invio-dallesito-sconosciuto) |
| ogni aliquota, obbligo e fornitore ha una fonte e una data | [COUNTRIES.md](COUNTRIES.md#fonti), [PROVIDERS.md](PROVIDERS.md) |
| le aliquote si confrontano ogni settimana con la banca dati della Commissione | `scripts/vat_rates.py`, `.github/workflows/audit.yml` |

**Da non dire**, perché oggi non è vero: «certificato», «accreditato», «provato con SdI», «usato in
produzione da», «garantisce la conformità», «funziona con 77 fornitori».

### Contro gli altri

Che cosa dichiara ogni progetto sulla propria pagina, e che cosa ha che qui manca.

| Progetto | Versione letta | Che cosa fa | Che cosa ha in più |
|---|---|---|---|
| [`factur-x`](https://pypi.org/project/factur-x/) | 7.10, 19/11/2026, BSD | Factur-X, Order-X, UBL | mette l'XML nel PDF, controlla con gli Schematron ufficiali |
| [`eu-einvoice`](https://pypi.org/project/eu-einvoice/) | 1.0.0, 24/10/2026, MIT | XRechnung, Peppol, ZUGFeRD e Factur-X | regole CEN, KoSIT e Peppol eseguite in locale, PDF/A-3 |
| [`ksef2`](https://pypi.org/project/ksef2/) | 1.4.0, 11/12/2026, MIT | tutta l'API di KSeF | certificati, permessi, esportazioni |
| [`ksef-client`](https://pypi.org/project/ksef-client/) | 0.28.0, 2/12/2026, MIT | KSeF, libreria e comando | accesso con certificato, scarico delle fatture ricevute |
| [`a38`](https://pypi.org/project/a38/) | 0.1.8, 10/1/2024, Apache 2.0 | FatturaPA, «only part of the specification» | verifica delle firme con i certificati delle autorità |
| [`fatturapa`](https://pypi.org/project/fatturapa/) | 0.2.0, 26/7/2026, MIT | legge FatturaPA, e dichiara di non validare | valori già scritti all'italiana, pronti da stampare |
| [`peppol-py`](https://pypi.org/project/peppol-py/) | 1.2.5, 19/10/2026, 0BSD | trasmette su Peppol | parla AS4, per chi è un access point |
| [`verifactu`](https://pypi.org/project/verifactu/) | 0.1.1, 23/3/2026, MIT | VERI\*FACTU, versione alfa | la consultazione dei registri già inviati |
| [`invoicetronic-sdk`](https://pypi.org/project/invoicetronic-sdk/) | 1.13, 10/12/2026, MIT | client di un solo servizio | l'assistenza di chi vende il servizio |
| [GOBL](https://github.com/invopop/gobl), in Go | 23/12/2026, Apache 2.0 | un modello e molti formati nazionali | Croazia, TicketBAI, B2B spagnolo, Ungheria, Francia, America Latina, e un'azienda dietro |

- **GOBL è il più vicino**, e copre più paesi. È scritto in Go: da un programma Python si usa con il
  suo comando o la sua API HTTP.
- **Fra i progetti Python letti, nessuno dichiara insieme** più paesi, il ciclo italiano, l'invio con
  più fornitori e un simulatore. È il posto da occupare.
- **Per un caso solo, un altro è meglio.** A chi lavora solo con KSeF conviene `ksef2`, a chi deve
  mettere l'XML nel PDF `factur-x`. Dirlo aiuta a essere creduti sul resto.

Il confronto invecchia: si rifà prima di usarlo.

## Prima di venderlo

| Tema | Com'è oggi | Che cosa serve |
|---|---|---|
| **Prova dal vivo** | nessuna | un account di prova di un intermediario italiano, poi una fattura vera concordata con chi la riceve ([PRODUCTION.md](PRODUCTION.md)) |
| **Assistenza** | segnalazioni su GitHub, nessun tempo promesso | un canale, un orario, un tempo di risposta diverso per uno scarto e per una domanda, almeno due persone che sanno rilasciare |
| **Aggiornamenti delle norme** | un controllo settimanale già scritto e la [lista di gennaio](RELEASING.md#a-gennaio) | chi li fa, entro quanti giorni da una modifica, per quante versioni indietro |
| **Garanzie** | licenza MIT, «as is» | in un contratto a pagamento un limite di responsabilità scritto bene: il patto che la esclude per dolo o colpa grave è nullo (art. 1229 c.c.). Una polizza professionale |
| **Responsabilità fiscale** | di chi emette (art. 21 DPR 633/72, dal 2027 art. 72 D.Lgs. 10/2026) | dirlo nel contratto, con chi guarda gli scarti e chi corregge |
| **Dati personali** | il pacchetto non raccoglie niente | chi ospita il servizio tratta i dati per conto del cliente: serve il contratto dell'art. 28 GDPR |
| **Conservazione** | un pacchetto da consegnare | l'accordo con un conservatore. L'accreditamento AgID non c'è più: i requisiti del [regolamento](https://www.agid.gov.it/sites/agid/files/2024-05/regolamento_sui_criteri_di_conservazione.pdf) valgono per chi conserva per una pubblica amministrazione, e sono un buon metro anche per gli altri |
| **Nome** | `einvoice` su PyPI è di un altro progetto | per venderlo, un nome proprio ([quelli liberi](RELEASING.md#se-un-giorno-tornasse-pubblico)), cercato fra i marchi registrati |
| **Consegna a un cliente** | un wheel, che contiene tutti i sorgenti | una licenza che dica che cosa può farne, e chi gli manda gli aggiornamenti |

### Chi pubblica software, dal 2026

Tre regole da portare a un avvocato, perché dipendono dal modello scelto.

- **Regolamento (UE) 2024/2847, ciberresilienza.** Un componente open source è messo sul mercato
  «solo se il componente è monetizzato dal suo fabbricante originario» (considerando 18). Conta come
  attività commerciale anche l'assistenza a pagamento che non serve solo a coprire i costi
  (considerando 15). Per un fabbricante l'obbligo di segnalare le vulnerabilità sfruttate vale dall'11
  settembre 2026. Dall'11 dicembre 2027 arrivano la valutazione dei rischi, la distinta dei
  componenti, il periodo di assistenza e la marcatura CE (artt. 13, 14 e 71). Le eccezioni per
  l'open source riguardano un codice condiviso apertamente: venduto da un repository privato, il
  pacchetto non le ha.
- **Direttiva (UE) 2024/2853, prodotti difettosi.** Dal 9 dicembre 2026 il software è un prodotto
  (art. 4). Resta fuori quello open source fornito in un'attività non commerciale (art. 2), e non si
  risarciscono i beni usati solo per lavoro (art. 6). La legge italiana di recepimento non è stata
  controllata.
- **Spagna.** Chi produce un programma di fatturazione firma una *declaración responsable* per ogni
  versione (RD 1007/2023, art. 13). Un programma non conforme costa 150.000 € per esercizio e per
  tipo (Ley 58/2003, art. 201 bis). Vale per il programma che usa il pacchetto, e chi lo vende deve
  sapere che cosa può dichiarare.

### Se si vende anche l'invio

Il pacchetto passa da un fornitore, con le credenziali di chi emette. Per trasmettere in proprio
serve un canale.

| Canale | Che cosa chiede |
|---|---|
| SdI, SdICoop o SFTP | l'[accreditamento](https://www.fatturapa.gov.it/it/sistemainterscambio/accreditamento-al-sistema-di-interscambio/), con accordo, certificati e prove |
| Peppol, come access point | iscrizione a OpenPeppol, accordo con [AgID](https://peppol.agid.gov.it/it/qualificazione-ap-smp/), prove; dal 1° ottobre 2027 la certificazione ISO/IEC 27001 |
| Francia, Slovacchia, Grecia | una piattaforma autorizzata o certificata dallo Stato: conviene un accordo con una esistente |

## Licenza e modelli

**Da decidere.** `pyproject.toml` e `LICENSE` dicono ancora MIT anche per la 0.13.0. Un repository
privato non cambia la licenza: chi riceve il wheel con scritto MIT può farne ciò che vuole, anche
pubblicarlo. Se la 0.13.0 deve restare dell'azienda si cambia licenza **prima** di consegnarla a qualcuno
fuori, e con chi ha contribuito al codice d'accordo.

Oggi è MIT: chiunque lo usa, lo modifica e lo rivende, anche in un prodotto chiuso, e tiene l'avviso
di copyright. Ciò che è già uscito resta MIT per sempre. Una versione futura può avere un'altra
licenza.

| Modello | Che cosa si vende | Va bene se | Attenzione a |
|---|---|---|---|
| **Assistenza** | risposte, aggiornamenti in tempi certi, integrazioni | c'è chi risponde | cresce con le persone |
| **Servizio ospitato** | un'API costruita sul pacchetto | si vuole un ricavo che si ripete | si diventa responsabili di dati, canali e continuità |
| **Licenza d'uso** | il pacchetto intero, a chi lo mette nel proprio gestionale | si vende a chi sviluppa | il cliente ha i sorgenti: conta il contratto, e chi gli manda le correzioni |
| **Moduli a pagamento** | pacchetti separati: PDF/A-3, regole ufficiali, paesi nuovi | il nucleo MIT porta gli utenti, quindi torna pubblico | il confine deve restare chiaro, e il nucleo utile da solo |
| **Doppia licenza** | la libertà di usarlo in un prodotto chiuso, su versioni future più restrittive | il codice è di pochi autori | da lì in poi serve un accordo con chi contribuisce. Una parte degli utenti resta alla versione MIT |
| **Motore dei propri prodotti** | i prodotti | è già così | l'SDK resta un costo, che i prodotti ripagano |

Due esempi pubblici: GOBL tiene il modello in Apache 2.0 e mette in AGPL 3.0 alcuni connettori, come
[quello di VERI\*FACTU](https://github.com/invopop/gobl.es.verifactu).
[`einvoicekit`](https://pypi.org/project/einvoicekit/) regala un client MIT e vende il servizio che
c'è dietro.

## Che cosa manca, paese per paese

Il calendario degli obblighi, con le fonti, è in [COUNTRIES.md](COUNTRIES.md#il-calendario).

| Paese | Oggi | Manca per venderlo lì |
|---|---|---|
| **Italia** | emissione, ricezione, SdI via intermediario, PEC o SdICoop, cassa, registri, registratori telematici Epson, RCH e Custom | la prova dal vivo, anche su un registratore; il file della LIPE; il manuale di Custom |
| **Polonia** | FA(3), invio, UPO e fatture ricevute | accesso con certificato (dal 2027 il token dipende da un regolamento atteso: [KSEF.md](KSEF.md#lo-stato-delle-regole-26122026)), saldo `ROZ` |
| **Spagna** | Facturae consegnata a FACe, VERI\*FACTU | il B2B del 2027, con la copia UBL all'AEAT; TicketBAI, SII, Navarra; la dichiarazione del produttore |
| **Germania** | XRechnung, XML di ZUGFeRD | il PDF/A-3, e le regole KoSIT nella suite |
| **Francia** | Factur-X in XML, UBL, CII; Chorus Pro per la PA, e i collegamenti con le piattaforme di [PROVIDERS.md](PROVIDERS.md) | il PDF/A-3, e l'accordo con una piattaforma autorizzata, che comunica anche i dati al fisco |
| **Belgio, Paesi Bassi, nordici** | Peppol BIS 3 con un access point | la prova con un access point |
| **Romania** | CIUS-RO, invio ad ANAF, fatture ricevute, originale firmato | la prova dal vivo, le regole CIUS-RO nella suite |
| **Austria, Lituania, Repubblica Ceca** | la PA attraverso e-Rechnung.gv.at, SABIS e le caselle di dati | la prova dal vivo |
| **Slovacchia** | Peppol BIS 3 | un fornitore certificato, obbligatorio dal 1/1/2027 |
| **Croazia** | EN 16931 senza estensioni | le estensioni croate: senza, il documento non basta |
| **Grecia, Ungheria** | il documento EN 16931 | myDATA e NAV Online Számla |
| **Portogallo** | il documento per la PA | ATCUD con il QR e SAF-T, adempimenti nazionali che il pacchetto non copre |
| **Regno Unito, Irlanda, Lettonia, Slovenia, Lussemburgo** | Peppol BIS 3 | niente di urgente: gli obblighi partono fra il 2028 e il 2029 |
| **Svizzera, Stati Uniti** | documento e regole di base | nessun obbligo fra imprese. QR-bill ed eBill in Svizzera, il calcolo dell'imposta locale negli Stati Uniti |
| **Altri dell'Unione** | Peppol BIS 3 verso la PA | la prova con un access point |

## In che ordine

1. Prova dal vivo con un intermediario italiano: sandbox, poi una fattura vera.
2. Repository privato ([DISTRIBUTION.md](DISTRIBUTION.md)), licenza della versione nuova, nome.
3. Scelta del modello, avvocato, contratto di assistenza.
4. Un primo cliente esterno, seguito da vicino. Le sue domande diventano documenti.
5. Ciò che chiedono di più fuori dall'Italia: PDF/A-3, regole ufficiali per UBL e CII, certificato
   KSeF.
6. La 1.0, quando l'API ha retto un cliente esterno senza rompersi.

## Domande aperte

Le risposte sono di chi possiede il progetto.

- **Prezzo**: per emittente, per documento, per applicazione o per ore di assistenza? Che cosa resta
  gratuito? Chi paga gli aggiornamenti delle norme?
- **Assistenza**: chi risponde ad agosto e a gennaio? Quanto può aspettare un cliente con una fattura
  scartata, che ha cinque giorni per correggerla?
- **Lingua**: documenti e messaggi sono in italiano. Fuori dall'Italia servono in inglese?
- **Paesi**: si resta forti in Italia o si inseguono gli obblighi del 2027?
- **Contributi**: chi collabora al codice privato firma un accordo che lascia all'azienda la scelta della
  licenza?
- **[CHOOSING.md](CHOOSING.md)** consiglia fornitori e registratori di cassa per nome: va bene a chi
  vende?

## Fonti

- Regolamento (UE) 2024/2847: https://eur-lex.europa.eu/eli/reg/2024/2847/oj/ita
- Direttiva (UE) 2024/2853: https://eur-lex.europa.eu/eli/dir/2024/2853/oj/ita
- Regolamento (UE) 2016/679, art. 28: https://eur-lex.europa.eu/eli/reg/2016/679/oj/ita
- RD 1007/2023: https://www.boe.es/buscar/act.php?id=BOE-A-2023-24840
- Ley 58/2003, art. 201 bis: https://www.boe.es/buscar/act.php?id=BOE-A-2003-23186
- Codice civile, art. 1229:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:regio.decreto:1942-03-16;262:2~art1229
- Regolamento AgID sui servizi di conservazione, artt. 1 e 3:
  https://www.agid.gov.it/sites/agid/files/2024-05/regolamento_sui_criteri_di_conservazione.pdf
- AgID, autorità Peppol italiana, con la data della ISO/IEC 27001: https://peppol.agid.gov.it/it/
- I progetti confrontati: la pagina di ciascuno, nella tabella
