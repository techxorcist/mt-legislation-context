# SRE brainstorm — what breaks, and what it costs, as users scale

**Written:** 2026-07-30 against `fa3104b5`, `mcp` 1.28.1, `fly.toml` as committed.
Measurements are from this worktree unless stated. Nothing here is implemented.

The remote server is one `shared-cpu-1x` / 2 GB machine in `sjc`, with one 8 GB
volume, serving a ~1.5 GB SQLite DB over streamable HTTP. It has been sized for
its current audience. This is an inventory of what gives way as that audience
grows, ordered by how likely it is to bite first.

---

## 1. The dominant stability risk: one slow query stalls the whole server

### What the code does

Every MCP tool in `mcp_server/server.py` is a synchronous `def`. In mcp 1.28.1,
`func_metadata.call_fn_with_arg_validation` dispatches on whether the tool is a
coroutine:

```python
if fn_is_async:
    return await fn(**arguments_parsed_dict)
else:
    return fn(**arguments_parsed_dict)          # <-- runs ON the event loop
```

There is no `anyio.to_thread.run_sync` anywhere in that path. So **every SQLite
query executes on the asyncio event loop**, and for its whole duration the
process serves no other client, completes no other request, and — this is the
part that turns a slowdown into an outage — **does not answer `/healthz`**.

A single shared read-only connection (`server._CONN`) would serialize queries
anyway, so fixing one without the other buys nothing.

### How slow can one query get

`search_bill_text` is the hot spot, and the cost is **not** where you would
guess. Measured against the built DB (667 MB, 16,283 FTS rows — production has
~59,000, so treat these as lower bounds):

| Query | Time |
| --- | --- |
| `search_bill_text('montana', limit=100)` | 42 ms |
| `search_bill_text('shall', limit=100)` | 64 ms |
| `search_bill_text('of', limit=100)` | 778 ms |
| `search_bill_text('the', limit=100)` | **2,111 ms** |
| `search_bill_text('the', limit=10)` | 281 ms |

Decomposing the 2.1 s case:

| Component | Time |
| --- | --- |
| `MATCH` + `snippet()` + `ORDER BY rank` + `LIMIT 100` | 2,194 ms |
| Same, **without** `ORDER BY rank` | 233 ms |
| The N+1 `documents` lookups (100 of them) | 3.5 ms |

**`ORDER BY rank` is the entire cost.** FTS5 must bm25-score every matching
document before it can return the top 100 — 7,132 documents for `"the"` in the
2025 session. The `LIMIT` does not bound the work; the *match cardinality* does.
The N+1 lookup that looks like the obvious problem is 0.2% of it.

Two things follow. First, cost scales with how *common* a term is, which is
exactly backwards from what a caller would expect. Second, it is trivially
reachable — not an attack, just an agent searching a common word.

Extrapolating to the Fly machine using the measured gap between the local
full build and the on-box rebuild (~15 s locally vs 3.5–13 min on Fly, i.e.
14–50×, the spread being CPU throttling — issue #12): **20–90 seconds of a
fully blocked event loop from one tool call.** That number needs to be
measured directly rather than extrapolated, but even a 10× factor blows the
health check. (The on-box rebuild itself is gone since #4; the throttling
that made it slow still applies to queries.)

### The cascade

`fly.toml` sets `interval = "30s"`, `timeout = "5s"`. A blocked event loop fails
the check. Enough consecutive failures and Fly restarts the machine. On restart:
boot pull, `fetch_text_packs`, and — if HEAD moved — a rebuild. With
`min_machines_running = 1` and no second machine, that is a **total outage**, and
if the traffic that caused it is still arriving, it recurs.

This is the failure mode most likely to produce the first real incident, and it
gets more likely with every user because it only needs *one* of them to search a
common word.

### Fixes, cheapest first

1. **Move tool execution off the event loop.** Make the tool functions `async
   def` wrappers that `await anyio.to_thread.run_sync(...)`, or register them
   already-async. Health checks then answer during a slow query. This alone
   converts the cascade into a latency problem.
2. **Give each worker thread its own connection** (thread-local, or a small
   pool), or the threads just queue on the shared one.
3. **Bound the FTS work.** Options, roughly in order of preference:
   - reject or narrow single-token queries below a selectivity threshold (a
     precomputed term-document-frequency table makes this a lookup);
   - drop `ORDER BY rank` when the match cardinality is large and return
     document-order results with an honest `"ranked": false` in the response;
   - apply a `sqlite3.set_progress_handler` interrupt at ~2 s so a pathological
     query returns a partial/error result instead of holding the process.
4. **Raise the health-check `timeout`** to something above the p99 tool latency,
   and add a `grace_period` that reflects reality. This is a mitigation, not a
   fix — do it alongside 1, not instead of it.

Item 1 is a small diff and removes the outage mode. It is the highest
value-per-line change on this page.

---

## 2. Single machine, single region, single volume

`min_machines_running = 1`, `auto_stop_machines = "off"`, one volume in `sjc`.
Every deploy, every restart, every OOM, and every stalled event loop is a full
outage. There is no canary and no failover.

Scaling out is not `fly scale count 2`, because the design is volume-bound: each
machine needs its own volume, its own clone, its own artifact install, and its
own refresh ping (the build workflow pings one URL; Fly would round-robin it,
so one machine would sit up to a poll interval stale). RUNBOOK §9 already warns
that a second machine appearing by accident doubles cost and serves stale.
Since #4 the per-machine cost of that is a download rather than a rebuild,
which is most of the way to the "read replicas" option below.

Realistic options, in increasing order of effort:

- **Accept it, and shorten recovery.** Most of the value is in §1 (stop causing
  restarts) plus §5 (make boots fast). A single machine that never falls over is
  better than two that both rebuild for an hour.
- **Read replicas from a shared artifact.** This is issue #4 done properly: build
  the DB in CI, publish it, and have N stateless machines download it at boot.
  Removes the volume, the per-machine rebuild, and the refresh-ping asymmetry all
  at once, and makes `fly scale count N` actually work. It is the structural
  answer, and it is a real project.
- **Regional latency** is not currently a problem worth solving. Montana users
  hitting `sjc` is fine; a second region is a cost multiplier for a benefit
  nobody has asked for.

---

## 3. Memory headroom

Measured peak RSS of a full build: **730 MB** — and that is with only two
sessions' text present locally. On the Fly machine the build runs *while the
server serves*, so the working set is build + server + whatever page cache the
OS can keep of a 1.5 GB DB, inside 2 GB.

`_load_documents` in `pipeline/db/build.py` accumulates every document's full
text for a session into a Python list before a single `executemany`. That is the
peak, and it scales with the largest session's text (20231 is 189 MB unpacked
today; 20271 will grow to that scale during the session).

There is no OOM today, but the margin is not large and it shrinks every session.
Cheapest mitigations: batch the `text_rows` insert in chunks of a few hundred
instead of one list, and — better — make the incremental rebuild
(`PLAN-incremental-rebuild.md`) the normal path so the full build is a nightly
event rather than a half-hourly one.

> **Superseded, 2026-07-30 (issue #26 / PR #30).** Two corrections to the above,
> both from a re-measurement with `getrusage(RUSAGE_SELF).ru_maxrss` inside the
> process, cross-checked against `/usr/bin/time -l`:
>
> - The 730 MB figure is low. The same build on `main` peaks at **872 MB** under
>   the same conditions (two sessions' text present). The method behind the
>   original number was not recorded, which is why this one states its own.
> - The mitigation landed as a **generator**, not chunking — `executemany` pulls
>   its parameter iterable lazily, so the peak is bounded by the single largest
>   document rather than by a chunk size. Peak fell to **359 MB** (−59%) with no
>   wall-time cost.
>
> **The bottleneck has therefore moved, and this section now names the wrong
> culprit.** With `_load_documents` stubbed out the build still peaks at 344 MB,
> so the document path costs ~15 MB over that floor and the largest remaining
> consumer is the per-session `bill_rows` / `action_rows` / `ballot_rows` /
> `all_bills` accumulation in `_load_session`. The argument here survives — the
> margin is not large and it shrinks every session — but the thing to watch is
> different. See **issue #33**, which measures the real peak on the Fly machine
> before anyone rewrites `_load_session`; all figures on this page are local and
> are lower bounds, since `sjc` holds all 17 sessions' text.

Note that an OOM kill on a single machine is indistinguishable from §1's
cascade from the outside. Both look like "the server restarted." Without metrics
(§8) you will not know which you are looking at.

---

## 4. Disk growth, and the `.git` problem

The 8 GB volume holds: the checkout (~1.4 GB with packs unpacked), the DB
(~1.5 GB), and a second copy of the DB during every rebuild. Floor today ≈
4.5 GB. It was already extended once (3 GB → 8 GB, 2026-07-19) after filling
mid-rebuild and crash-looping.

The part that is not yet budgeted is `.git`. `deploy/entrypoint.sh` does a
**full clone**. `size-pack` is 102 MiB today at a daily-canary cadence
(33 data commits in the last 30 days). In session at 30-minute cadence,
Mon–Sat, roughly 12:00–06:00 UTC, that is ~36 commits/day over ~110 days —
**~4,000 commits**, each rewriting changed bill JSONs and appending to the
changelog. Multi-GB growth over the session is plausible, and it lands on the
same volume as the two DB copies.

Two mitigations, and they interact:

- **Shallow clone the volume checkout** (`git clone --depth N`, `git pull` keeps
  it shallow). The Fly machine only needs `HEAD` and the working tree; it has no
  use for history. This decouples volume growth from repo history entirely.
- **But** the incremental rebuild design derives its dirty set from
  `git diff <db_commit>..<HEAD>`. If the DB's commit has been truncated out of a
  shallow clone, that diff fails. `PLAN-incremental-rebuild.md` §5 already
  requires escalating to a full rebuild when the old commit is unreachable —
  which is correct, but means the depth must comfortably exceed the number of
  commits between refreshes. Depth 50 at a 30-minute cadence is ~a day of slack.

Also worth doing before January: check `df -h /data` monthly during session
(RUNBOOK §9 says so), and confirm the volume can be extended online without a
restart (it can — `fly volume extend`) so a squeeze is not an outage.

---

## 5. Boot time is your recovery time

Every restart — deploy, OOM, health-check kill, secret rotation — costs a boot
pull, a `fetch_text_packs`, and possibly an artifact install. The
non-blocking-boot work already landed means the server serves stale data
immediately rather than being down for the duration, which is the single
best resilience property the system has.

Two cases still have nothing safe to serve and answer 503: first boot on an
empty volume, and a schema change. Since #4 both are a download of the
prebuilt artifact (~300 MB; about a minute), not a rebuild: the first is what
you hit if the volume is ever lost or corrupted, and "restore from scratch"
is clone + text packs + artifact. The second needs no maintenance window any
more (RUNBOOK §9, "Deploying a schema change").

If you do nothing else structural, knowing that number is worth writing down:
**cold-start-to-serving is a few minutes** (clone ~120 MB, text packs ~40 MB,
artifact ~300 MB, all I/O). That is your RTO for volume loss — provided the
build workflow is healthy; if it is not, the fallback is the old on-box
rebuild after the two-hour grace.

---

## 6. Auth and abuse

Two known gaps, both already visible:

- **No rate limiting at all** (issue #9) — not on auth failures, not on
  successful requests. One misconfigured client in a retry loop, or one agent in
  a tool-call loop, is indistinguishable from an attack and has the same effect
  as §1: a saturated event loop.
- **Token rotation is not transparent.** RUNBOOK §9: a client holding a revoked
  token retries the discovery + auth cascade indefinitely, producing a sustained
  401 stream until every holder updates. With more users, rotation becomes an
  event you have to coordinate rather than a command you run.

The static-token model (`MCP_AUTH_TOKENS="tok1:jason,tok2:github-actions"`) is
fine for a handful of known clients and does not scale past maybe a dozen:
adding a user means a `fly secrets set`, which **restarts the machine**, which
costs a boot pull. Ten users is ten restarts.

Order of work if the audience grows:

1. Per-token request rate limiting (a token bucket in middleware; it also caps
   the §1 blast radius).
2. Move tokens out of the environment into a small table on the volume, so
   adding a user is a write, not a restart.
3. Only then think about OAuth. **Do not touch the discovery endpoints casually
   —** RUNBOOK §9's auth invariant is that `/.well-known/oauth-*` must 404, never
   401, and the trap is that breaking it only affects *new* connector setups
   while existing ones keep working. Any auth rework must keep
   `tests/test_remote_auth.py` and `tests/test_remote_app.py` green.

Also worth an explicit decision, since the repository is public (RUNBOOK §3):
the *data* is public, but the *server* stays token-gated. If the intent is
for anyone to use the MCP server, that is a different auth design and a very
different cost model than §7 assumes.

---

## 7. Costs

Verify current rates at `fly.io/docs/about/pricing` before budgeting — the
point here is which line items scale with users, not the exact dollars.

### Fixed, today

| Line item | Basis | Rough monthly |
| --- | --- | --- |
| `shared-cpu-1x`, 2 GB RAM, always on | machine + RAM | ~$5–10 |
| 8 GB volume | ~$0.15/GB/mo | ~$1.20 |
| GitHub Actions | free for a public repository (RUNBOOK §3) | $0 |
| Release-asset bandwidth (text packs) | free for public repos, fair use | $0 |
| **Total** | | **~$7–12/mo** |

This is essentially flat with respect to users. Nothing about serving 10 users
costs meaningfully more than serving 1.

### What scales with users

**Egress** is the only true per-user cost, and the tool surface already bounds
it well: `get_bill_text` caps at 100,000 chars, `search_bill_text` at 100 hits,
`search_bills` at 200, `whats_new` at 1,000 events. So a heavy call is ~100 KB
and a typical one is single-digit KB.

At ~$0.02/GB in North America, and generously assuming 20 KB average per call:

| Users | Calls/user/day | Egress/mo | Cost/mo |
| --- | --- | --- | --- |
| 10 | 50 | ~0.3 GB | ~$0.01 |
| 100 | 50 | ~3 GB | ~$0.06 |
| 1,000 | 100 | ~60 GB | ~$1.20 |
| 10,000 | 100 | ~600 GB | ~$12 |

**Egress is not the problem.** Even at 10,000 users it is comparable to the
machine. The response caps are doing real work here and should not be relaxed
without redoing this table.

**Compute is the problem.** The costs that actually bite are step functions
triggered by §1:

| Trigger | Response | Cost delta |
| --- | --- | --- |
| p99 latency climbing | upsize to `shared-cpu-2x`/4 GB | ~2× machine cost |
| Sustained CPU saturation | move to a `performance-1x` | ~5–8× machine cost |
| Need redundancy | 2 machines + 2 volumes | ~2× everything |

A `performance-1x` would also take the throttling out of query latency (the
rebuild it would have sped up no longer runs on the box since #4). If you
find yourself paying for it anyway, note that it partially substitutes for
the incremental-rebuild work —
though it substitutes for it at ~$40–60/mo forever, versus a bounded amount of
engineering once.

**The honest summary:** at any plausible audience for a Montana legislative
corpus, this stays a **sub-$50/month** service. The risk is not the bill. It is
that a single blocked event loop takes the whole thing down and there is nothing
watching to tell you it happened.

---

## 8. You cannot currently see any of this

There are no request metrics, no latency histogram, no error rate, no
concurrency gauge. The observability surface is: `fly logs`, `/healthz`, and a
red GitHub Actions run.

That means every scenario on this page — §1's stall, §3's OOM, §6's retry storm
— presents identically from outside as "it restarted," and you would learn about
it from a user rather than from a signal.

Minimum viable, in rough order of value per effort:

1. **Structured request logging**: tool name, duration, result size, token
   fingerprint (already computed for auth logging — reuse it, never log the
   token itself). Answers "what was slow" and "who was hammering it."
2. **Extend `/healthz`** with rolling counters: requests in the last minute, p50
   / p99 tool duration, current rebuild state. It is already the endpoint you
   `curl` when worried; make it worth curling.
3. **A slow-query log** at, say, >1 s, with the tool name and arguments. This
   would have found §1 without a benchmark.
4. **An external uptime check** — anything that pings `/healthz` from off-Fly
   and notifies you. Fly's own health check restarting the machine is not an
   alert; it is a silent remediation of a problem you never hear about.
5. **Prometheus/OTel** only if 1–4 stop being enough. They probably will be.

---

## 9. Suggested order of work

Ranked by (risk removed) ÷ (effort), assuming the January 2027 deadline:

| Priority | Work | Why now |
| --- | --- | --- |
| 1 | §1.1 — tool execution off the event loop, per-thread connections | Removes the outage cascade. Small diff. |
| 2 | §8.1 + §8.3 — request + slow-query logging | You cannot manage what you cannot see, and this is a day's work. |
| 3 | §1.3 — bound FTS work / query interrupt | Closes the trivially-reachable stall. |
| 4 | `PLAN-incremental-rebuild.md` | Removes near-continuous in-session CPU; needs a pre-January schema window. |
| 5 | §4 — shallow clone on the volume | Cheap, and prevents a mid-session disk squeeze. |
| 6 | §6.1 — per-token rate limiting (issue #9) | Caps blast radius of both abuse and bugs. |
| 7 | §8.4 — external uptime check | Turns silent restarts into known events. |
| 8 | Issue #4 — prebuilt DB artifact | The structural fix for §2 and §5. Biggest project; do it after the session unless #2 becomes urgent. |

Items 1–3 are, together, roughly one focused week and remove the most likely
incident entirely. Everything else is improvement; those three are insurance.

---

## 10. Related

- `docs/RUNBOOK-2027.md` §9, §10 — current operational behavior and its limits
- `docs/PLAN-incremental-rebuild.md` — §4.6 (WAL), §5 (shallow-clone interaction)
- Issue #4 — prebuilt DB artifact; Issue #9 — rate limiting

### Tracking

Filed 2026-07-30. Milestone **M1 — Reliability insurance** is §9's items 1–3,
the ones that are insurance rather than improvement.

| Section | Issue | Milestone |
| --- | --- | --- |
| §1.1, §1.2 — tool execution off the event loop, per-thread connections | #13 | M1 |
| §1.3 — bound the FTS work | #14 | M1 |
| §8.1, §8.3 — request logging, slow-query log | #15 | M1 |
| §8.2 — `/healthz` counters | #16 | M1 |
| §3 — build peak RSS | #26 (landed as PR #30), #33 (measure on Fly) | M5 |
| §4 — shallow clone | #25 | M5 |
| §6.1 — rate limiting | #9 | M5 |
| §8.4 — external uptime check | #27 | M5 |
| §2, §5 — prebuilt DB artifact | #4 | unmilestoned (post-session) |
