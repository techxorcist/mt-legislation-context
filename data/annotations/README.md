# Curation overlay — `data/annotations/`

An **optional** layer of human-authored context on top of the machine-ingested
record. The pipeline never writes here; a person does. Everything under `data/`
outside this directory is derived from the Montana Legislature API and must not
be hand-edited — this is the one place editorial judgment lives.

Each annotation is a small YAML file that attaches notes to **one bill**. At
build time, `pipeline/db/build.py` merges every enabled annotation into a JSON
`annotations` column on the matching `bills` row, and the MCP `get_bill` tool
returns it under `"annotations"`. Bills without an annotation have `NULL` there.

## File naming

- `*.yml` — **enabled**; loaded into the build.
- `*.yml.disabled` — **ignored** (parked drafts / examples). See
  [`example.yml.disabled`](./example.yml.disabled).

One bill per file. Name files however you like (e.g. `hb2-2025.yml`); only the
`.yml` vs `.yml.disabled` suffix is significant.

## Schema

| Field | Required | Type | Meaning |
| --- | --- | --- | --- |
| `session` | yes | int | Session ordinal locating the bill (e.g. `20251`). |
| `identifier` | yes | string | Bill key; tolerant (`"HB 2"`, `"hb2"`, `"HB-2"` all resolve). |
| `explanation` | no | string | Plain-language note on what the bill does / why it matters. |
| `tags` | no | list of strings | Free-form topic tags. |
| `is_key_bill` | no | bool | Flag a bill as significant for consumers. |
| `category` | no | string | A single high-level category label. |

`session` + `identifier` locate the row and are dropped from the stored JSON;
the remaining fields are stored verbatim. Unknown fields are ignored. A file
that is not a YAML mapping, or is missing `session`/`identifier`, fails the build
loudly (so a malformed annotation can never silently vanish).

## Example

```yaml
session: 20251
identifier: HB 2
explanation: The general appropriations act — the state's main budget bill.
tags: [budget, appropriations]
is_key_bill: true
category: appropriations
```

Adding, editing, or removing an annotation takes effect on the next
`uv run python -m pipeline.db.build`.
