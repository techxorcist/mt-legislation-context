# Contributing

This project has one maintainer. It publishes Montana legislative data that
people rely on, so every change is reviewed for accuracy first.

What is welcome:

- data accuracy reports,
- bug reports,
- small code fixes, with tests.

No collaborator access is granted. Send changes as pull requests from a fork.

## Found wrong data?

Open a **Data accuracy report** (Issues > New issue). Give the session, the
bill or LC number, which tool or field is wrong, what it shows, and a link to
what the Legislature shows. You do not need to know why it is wrong.

Corrections are made by a code fix or a fresh scrape. Where neither can remove a
wrong record, the maintainer removes it in a commit of its own that says so. The
git history records what changed and when.

## The `data/` directory

`data/` is written by the pipeline. The exceptions are the maintainer's: adding
to the `data/annotations/` overlay, and removing a wrong record as described
above.

**A pull request that changes any file under `data/`, including
`data/annotations/`, is closed unread, whatever else it contains.** This is not
a judgement of the change. A hand-edited record cannot be told apart from a
scraped one later, and for older sessions nothing routinely rewrites it. Report
the error instead.

## Code changes

Bugs go in the **Code or server problem** issue form. For anything larger than
a small fix, open an issue before writing it.

- Run the tests with [uv](https://docs.astral.sh/uv/):
  `uv sync --frozen && uv run pytest -q`.
- Add or update a test for any change in behaviour. If the change alters a
  derived value (a status, a vote result, a progress step), include a real
  example: the bill, and what the Legislature's record says.
- One change per pull request. Pull requests are squash-merged.

These paths get extra scrutiny, and changes to them are normally made by the
maintainer:

- `.github/`. Workflows run with write access to this repository, so a workflow
  change from an outside contributor is read especially closely.
- `pipeline/config/*.json`. These tables decide how actions, statuses and votes
  are classified, and several are ported from Montana Free Press (see
  `NOTICE`). `legacy_keys.json` is generated, not edited.
- `docs/openapi/` and the generated part of `docs/API-REFERENCE.md`. They are
  built from the Legislature's own API documents by a daily job.
- `uv.lock`, `Dockerfile` and `deploy/`.

Dependency and action updates are handled by the maintainer and Dependabot.
Please do not send version-bump pull requests.

## Security problems

Do not open an issue. See [`SECURITY.md`](./SECURITY.md).

## Licence

Code contributions are accepted under the BSD 3-Clause licence in
[`LICENSE`](./LICENSE). [`LICENSE-DATA.md`](./LICENSE-DATA.md) says how data is
treated.

Questions: support@techxorcist.net
