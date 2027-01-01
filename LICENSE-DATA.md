# Data licence

This repository holds three kinds of data. They are treated differently.

## 1. Records of the Montana Legislature: no licence claimed

Bill, draft, action, vote, legislator, committee and document records under
`data/`, and the OpenAPI documents and reference tables under `docs/openapi/`,
come from the Montana Legislature's public services. They are the State's
public records. They are redistributed here as received, with per-session
provenance in `data/sessions.json`. This project claims no rights in them and
grants none; the BSD licence in `LICENSE` does not apply to them.

## 2. Data this project derives: CC0 1.0

What this project computes from those records is dedicated to the public
domain under the Creative Commons CC0 1.0 Universal Public Domain Dedication:
<https://creativecommons.org/publicdomain/zero/1.0/>

That covers derived statuses and progress steps, the changelog, statute
references extracted from bill text, the extracted text itself as a
transcription, and the built database's derived tables. To the extent possible
under law, the author waives all copyright and related rights in that data.
No attribution is required. It comes with no warranty: it is derived
mechanically and can be wrong, so check anything that matters against the
Legislature's own record.

## 3. Procedure configuration ported from Montana Free Press: BSD 3-Clause

`pipeline/config/{actions,bill_statuses,bill_types,vote_thresholds}.json` are
adapted from Montana Free Press's capitol-tracker-2025 and remain under its
BSD 3-Clause licence. See `NOTICE`.
