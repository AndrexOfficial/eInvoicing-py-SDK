## What this changes

<!-- One or two sentences. What behaviour is different afterwards, and for whom? -->

## Checks

- [ ] `pytest -q` passes
- [ ] `ruff check .` and `mypy` are clean
- [ ] New behaviour has a test that **fails without the change** (revert it, watch it go red)
- [ ] No data of real people or companies, no credentials
- [ ] If the public API changes: `python scripts/public_api.py --write`, and nothing breaks for who updates; what changes
      by itself is in the «Aggiornare» part of the CHANGELOG entry

If this touches tax data (rates, country profiles, mandates) or a provider's card:

- [ ] The official source is written next to the fact, with the day it was read
- [ ] The relevant `*_VERIFIED_AS_OF` date moved, after reading the whole group again
- [ ] Anything that cannot be stated with confidence is *absent*, not guessed
- [ ] `providers_table.py --write` and `countries_table.py --write` have been run

If this touches a renderer or a parser:

- [ ] The XML passes the official schema
- [ ] Round-trip still exact (`tests/test_parsing.py`)
- [ ] Any new format limitation is documented in [`docs/PARSING.md`](../docs/PARSING.md)
