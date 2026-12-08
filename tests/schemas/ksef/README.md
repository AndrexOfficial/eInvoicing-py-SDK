# Schemi ufficiali KSeF — solo per i test

Copie non modificate degli schemi con cui KSeF controlla una fattura polacca
(stato 430, «Błąd weryfikacji pliku faktury») e dei file d'esempio del Ministero
delle Finanze. Servono a `tests/test_ksef_schema.py`, `tests/test_ksef_read.py` e
`tests/test_ksef_transport.py`.

| File | Fonte | Scaricato |
|---|---|---|
| `schemat_FA(3)_v1-0E.xsd` | Centralne Repozytorium Wzorów Dokumentów Elektronicznych, http://crd.gov.pl/wzor/2025/06/25/13775/schemat.xsd — identico byte per byte a `faktury/schemy/FA/schemat_FA(3)_v1-0E.xsd` di https://github.com/CIRFMF/ksef-docs | 2026-12-08 |
| `StrukturyDanych_v10-0E.xsd`, `ElementarneTypyDanych_v10-0E.xsd`, `KodyKrajow_v10-0E.xsd` | http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/01/05/eD/DefinicjeTypy/ (gli import dello schema FA(3)) | 2026-12-08 |
| `upo-v4-3.xsd` | https://github.com/CIRFMF/ksef-docs, `faktury/upo/schemy/upo-v4-3.xsd` (lo schema dell'UPO che l'API indica) | 2026-12-08 |
| `przyklady/FA_3_Przyklad_*.xml` | «Przykładowe pliki dla struktury logicznej e-Faktury FA(3)», https://ksef.podatki.gov.pl/pliki-do-pobrania-ksef-20/ — rinominati senza la «ł» nel nome, contenuto invariato | 2026-12-08 |
| `przyklady/upo-faktura-kontekst-id-nip.xml` | https://github.com/CIRFMF/ksef-docs, `faktury/upo/przyklady/v4-3/kontekst-nip/` | 2026-12-08 |

SHA-256 dello schema FA(3): `b646b6b525f51adf1bb2545f111fc8ca6e7aa6dd2f98948f1667d3695c06d958`.

Lo schema FA(3) importa i tipi del Ministero da URL `http://crd.gov.pl/...`: i
test li risolvono verso queste copie con un `etree.Resolver`, così i file restano
identici agli originali e i test non vanno in rete.

I file d'esempio servono al lettore: sono scritti da chi ha fatto lo schema,
quindi provano che il pacchetto legge ciò che scrivono gli altri e non solo ciò
che scrive lui. Alcuni contengono numeri KSeF inventati (la somma di controllo
non torna): sono esempi di struttura, non documenti veri.

Quando il Ministero pubblica una nuova versione: sostituire i file, aggiornare
la tabella e far girare `pytest tests/test_ksef_schema.py`.
