# Schemi ufficiali FatturaPA — solo per i test

Copie non modificate degli schemi con cui SdI controlla il formato del file
(scarto `00200 — file non conforme al formato`). Servono a
`tests/test_fatturapa_schema.py`: prima di questi, il renderer era provato solo
contro il proprio parser, e un errore commesso da entrambi — `DatiDDT` scritto
come un ordine d'acquisto — passava ogni test mentre SdI avrebbe scartato il file.

| File | Fonte | Scaricato |
|---|---|---|
| `Schema_VFPR12_v1.2.3.xsd` | Agenzia delle Entrate, *Specifiche tecniche versione 1.9* — https://www.agenziaentrate.gov.it/portale/specifiche-tecniche-versione-1.9 | 2026-09-25 |
| `xmldsig-core-schema.xsd` | W3C — https://www.w3.org/TR/2002/REC-xmldsig-core-20020212/xmldsig-core-schema.xsd | 2026-09-25 |
| `Schema_VFSM10_v1.0.2.xsd` | Agenzia delle Entrate, *Specifiche tecniche versione 1.9* (fattura semplificata) — stessa pagina | 2026-12-03 |
| `MessaggiFatturaTypes_v1.0.xsd` | Agenzia delle Entrate, *Specifiche tecniche versione 1.9* (ricevute per le fatture fra privati) — stessa pagina | 2026-12-03 |
| `MessaggiTypes_v1.1.xsd` | FatturaPA, messaggi per la pubblica amministrazione — https://www.fatturapa.gov.it/export/documenti/messaggi/v1.1/MessaggiTypes_v1.1.xsd | 2026-12-03 |
| `Schema_VFPR12_v1.2.4.xsd` | Agenzia delle Entrate, *Specifiche tecniche versione 1.10 (utilizzabili dall'11 gennaio 2027)* — https://www.agenziaentrate.gov.it/portale/specifiche-tecniche-versione-1.10-utilizzabili-dall-11-gennaio-2027 (file `schema_vfpr12_v1-2-4_24112026`). Identico byte per byte a `Schema_VFPR12_v1.2.4.xsd` e a `Schema_VFPA12_v1.2.4.xsd` di fatturapa.gov.it («Documentazione valida dal 11 gennaio 2027»). SHA-256 `0b238434…8e7b31` | 2026-12-08 |
| `Schema_VFSM10_v1.0.3.xsd` | Stessa pagina delle specifiche 1.10 (file `schema_vfsm10_v1-0-3_24112026`), identico a quello di fatturapa.gov.it. SHA-256 `1935e450…7f3f8c` | 2026-12-08 |

**Due versioni dello schema, tutte e due vendorizzate.** Il pacchetto scrive
per lo schema che SdI accetta il giorno della trasmissione: 1.2.3 (e FSM10
1.0.2) fino al 10 gennaio 2027, 1.2.4 (e FSM10 1.0.3) dall'11. Rispetto alla
1.2.3 la 1.2.4 cambia solo le descrizioni (i riferimenti passano ai testi unici)
e aggiunge il regime `RF21`; la FSM10 1.0.3 toglie anche un tipo `Art73Type`
che nessun elemento usava. `tests/test_fatturapa_spec110.py` valida la stessa
matrice di casi contro entrambe le versioni.

Gli ultimi tre servono a `tests/test_fatturapa_schema.py` (la fattura
semplificata) e a `tests/test_mock_sdi.py` (le ricevute che l'ambiente di mock
produce): una ricevuta simulata che il lettore del pacchetto sa leggere ma che
non ha la forma di quelle vere proverebbe il lettore contro sé stesso.

Lo schema FatturaPA importa quello della firma da un URL remoto: il test
riscrive quell'import verso la copia locale **in memoria**, così i file restano
identici agli originali e i test non vanno in rete.

Quando esce una nuova versione delle specifiche: aggiungere il file accanto agli
altri (lo schema in vigore il giorno della trasmissione decide quale si usa: vedi
`FatturaPASchema` in `src/einvoice/enums.py`), aggiornare la tabella e far
girare `pytest tests/test_fatturapa_schema.py tests/test_fatturapa_spec110.py`.
