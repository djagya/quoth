# Evaluation

One standard for measuring recall. `quoth.evals` is the evaluation API and `quoth eval` the
CLI:

| Command | What it does |
|---|---|
| `quoth eval validate SET` | check a set and its manifest against the eval set format (v1 or v2) |
| `quoth eval convert --from golden-v1\|golden-v3\|ledger-updates IN OUT` | convert another format to eval set v1 (writes OUT and its manifest) |
| `quoth eval fixture [SRC] --out DIR [--model M]` | build a fixture's stores (snapshot, ledger, `state.db`, both lanes) from text; `SRC` defaults to the shipped `eval/public` |
| `quoth eval run SET [--split dev\|test] …` | score a set against the real prefetch path and write a receipt |
| `quoth eval suite validate\|run\|compare …` | run every set of a suite on one target, and compare two suite runs set by set ([Suites](#suites)) |
| `quoth eval compare A B [--tolerances FILE]` | gate-style diff of two receipts |
| `quoth eval sweep [NAME=]RECEIPT… [--reference live\|none] [--max-loss 0.01] [--max-lost-hits N]` | replay relevance-gate thresholds on receipts' candidates, against the live gate |
| `quoth eval online --log DIR [--days N] [--since T] [--until T] [--max-turns N]` | aggregate readout of the sidecar's prefetch log, with the late-tail window report |
| `quoth eval review QUEUE --out SET [--db SNAPSHOT]` / `--stats` | review the sidecar's captured misses into a private v2 set ([Mining real questions](#mining-real-questions)) |
| `quoth eval label-claims SET --ledger DB --out NEWSET` / `quoth eval review-claims NEWSET` | propose claims gold for a set's rows from a ledger, and confirm it in a terminal ([Labelling claims gold](#labelling-claims-gold)) |

```python
from quoth.evals import load_set, validate, run_set, Receipt, InProcessTarget, compare

evalset = load_set("eval/public/set.jsonl")          # validates the set and its manifest
target = InProcessTarget.build(db=..., ledger=..., model="hash-ngram")
receipt, _ = run_set(evalset, target)                 # one dry-run prefetch per row
receipt.write("run.json")                             # ids and metrics only, no text
```

Privacy: public sets and fixtures are synthetic and live in `eval/public/`. Keep private
sets outside the repository and load them by path. Nothing the tools print or write by
default contains question text, note paths or excerpts.

## Eval sets (v1 and v2)

A set is a JSONL file plus a sibling manifest (`set.jsonl` → `set.manifest.json`). JSON
Schema: [`eval/schema/evalset-v2.schema.json`](../eval/schema/evalset-v2.schema.json) (the
row, with the manifest under `$defs/manifest`; the v1 schema stays for reference).
`eval validate` checks the schema and the cross-field rules below. v2 only adds optional
fields: every v1 row is a valid v2 row, v1 manifests still load, and `write_set` writes v2.

### Row

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | `[A-Za-z0-9._-]{1,128}`, unique in the set |
| `question` | yes | 1–2048 characters, exactly what the user typed |
| `lang` | yes | language code (`en`, `ru`, `pt-BR`) |
| `asked_at` | no | ISO date or datetime the question was asked |
| `context` | no | preceding turns `[{role: user\|assistant, text}]`, oldest first |
| `kind` | yes | `fact`, `preference`, `person`, `project_state`, `decision`, `temporal`, `knowledge_update`, `unanswerable`, `episodic`, `followup` |
| `origin` | yes | `real_user` (the owner typed it), `assistant_query` (the assistant asked memory), `authored` (written for the set), `synthetic` (made up) |
| `expect` | yes | see below |
| `tags` | no | free strings (`scope:work`, `legacy_kind:adversarial`) |
| `meta` | no | source-format fields kept for exact round-trips |

`expect`:

- `abstain` (bool): nothing should be injected. It is true exactly when `sources` is empty;
  `unanswerable` rows always abstain; `followup` rows need `context`.
- `sources`: what counts as the answer, any of which may match: `{store, match}` with
  `store` one of `vault` (snapshot evidence), `claims` (accepted ledger claims), `owner`
  (the owner lane), `assistant` (the assistant lane), and `match` exactly one of
  - `{path}`: a vault-relative note path (vault only);
  - `{locator}`: `path:start-end`, `hermes:<session>:<message>`, or `claim:<id>`;
  - `{claim_text_contains}` or `{subject_key}`: claims only;
  - `{claim: {text, id?, subject_key?, follow?}}`: claims only, a ledger-stable anchor resolved
    against the target ledger at run time and followed through edits and supersedes
    ([Claims gold](#claims-gold)); the way to name an expected claim on a ledger that changes;
  - `{text_contains}`: a case-insensitive substring of the candidate's text.
- `stale` (optional): sources that must not be injected (superseded values of a knowledge
  update).
- `answer_hint` (optional): private sets only; never printed or copied into a receipt.
- `groups` (v2, optional): all-of evidence for a question that needs several notes:
  `[{name, any_of: [source…]}, …]`, at least 2. Every group is needed; `sources` must list
  exactly the groups' sources, so v1 readers (the nightly gate) see their any-of union.
- `negatives` (v2, optional): judged look-alikes that must not be injected (another person
  with the same name, an older version of a note). Unlike `stale`, a leak is reported, not a
  failure of the row.
- `claims_judged` (v2, optional, answerable rows): the row's claims sources are every claim
  that answers it, possibly none. Each claim injected on such a row is then known right or
  wrong, which `stores.claims.judged_precision` measures; rows without it count for claims
  hit rates only.

v2 row fields, all optional:

| Field | Meaning |
|---|---|
| `split` | `dev` (thresholds and sweeps tune on it) or `test` (reported only). A row without a split belongs to both. Keep rows that share gold notes in one split. |
| `cluster` | id of rows that share gold notes, for assigning splits |
| `hops` | 1–4: notes the answer combines |
| `abstain_reason` | abstain rows only: `no_memory_needed` (chit-chat, general knowledge, a pure task), `not_in_vault` (plausible but absent), `false_premise` (assumes something the stores contradict or lack), `near_miss` (a look-alike exists and must not be injected) |
| `provenance` | `{author, created_at, reviewed_by, reviewed_at, review, mined_from}`; `author` is required (`owner`, `assistant`, `llm:<model>`, `script:<name>`). `review` is `accepted` (default), `edited`, `draft`, `rejected` or `pending` (a machine proposal waiting for the owner, as `eval label-claims` writes): drafts, pending and rejected rows stay in the file for review and are not scored. |
| `paraphrase_of` | another row of the set with the same information need |

### Manifest

```json
{"schema": "quoth-evalset/v2", "privacy": "public|private", "sha256": "<of the JSONL bytes>",
 "rows": 29, "counts": {"kind": {}, "origin": {}, "lang": {}, "abstain": {"true": 3, "false": 26},
                        "split": {"none": 29}, "review": {"accepted": 29}, "groups": 0, "abstain_reason": {}},
 "fixture": "eval/public", "source": {"format": "golden-v1", "sha256": "<of the converted input>"}}
```

A v1 manifest has only the first four counts; `counts.claims_judged` appears only when a row
sets `claims_judged`. `fixture` names the store set the rows target;
`any` marks a set that runs on any stores (the shipped no-memory set). Converters and `write_set` write the
manifest; a private set and its manifest are written with mode 0600.

### Converters

| `--from` | Input | Mapping |
|---|---|---|
| `golden-v1` | `{id, question, lang, expected_paths, scope, kind}` rows (e.g. `eval/golden.jsonl`) | paths become vault sources; `adversarial` → `unanswerable`, `project` → `project_state`, unknown kinds → `fact`; the original kind and scope are kept as `legacy_kind:` and `scope:` tags; `--origin` (default `authored`) |
| `golden-v3` | rows with `asked_at`, an origin (`real_user`, `assistant_query`, `authored`) and optional `answer_hint` | paths become vault sources; `project-state` → `project_state`; `answer_hint` → `expect.answer_hint`; `domain`, `post_snapshot`, `source_kind`, `temporal_kind`, `expected_event` → `meta`. When a package `manifest.json` sits next to the input, its `dataset.sha256` must match |
| `ledger-updates` | `{id, steps, query, current, stale}` | a `knowledge_update` row with `current` as a claims source and `stale` as stale sources; the steps go to a ledger seed (`OUT.ledger-seed.jsonl` or `--seed-out`) |
| `private-v2` | the private gate runner's `real-questions-v2.jsonl`: `{id, question, expected_paths}` plus optional `kind`, `lang`, `origin`, `asked_at` | paths become vault sources; origin `real_user` unless the row records one (`--origin` overrides the default); provenance author `owner`; a missing `lang` is `und`; kinds map as for golden-v1. Rows the runner never scored (no expected paths, or kind `adversarial`/`unanswerable`) become abstain rows, their paths kept as `meta.unjudged_expected_paths`; other keys go to `meta` |

Both golden mappings have exact inverses, so converting back gives the original rows. Default
privacy is `private`; pass `--privacy public` only for synthetic input.

## The harness: `eval run`

Each row is one `POST /v1/prefetch` with `dry_run: true` (nothing is marked used) and
`k_candidates` (default 10, max 20). In a dry run the sidecar returns, besides what it
injected, `detail.candidates`: one ranked list per store before injection (claims, vault
evidence, and both lanes searched without their score floor), each item flagged `injected`.
Serving is unchanged: what is injected is chosen from the live pool of each store, whatever
the candidate depth. Vault and claim candidates also carry the relevance gate's view: `pool`
(in the live pool a turn judges), `lexical` (share of the query's content words in the
injected text; vault hits also `matched`, the count; claims also `gate_score`), `passed` and
`gate` (the reason). With a reranker loaded, they also carry `rerank` and `rerank_ms`.
`score` per store is described in [HERMES.md](HERMES.md#recall-v1prefetch). Vault candidates
also carry `via` (the retrieval lists that found the hit: `dense`, `bm25`, `trigram`, `named`)
and `named` (the query names the hit's note: the gate's `name` rule).

With a vault store, each row also makes the explicit `evidence_bundle` call the assistant's
tool makes (`k` 10, the row's search text), so the receipt scores both paths on one run: the
prefetch candidates (`metrics`) and the explicit bundle (`explicit`).

### Retrieval modes

`--retrieval dense` (default, as the sidecar serves: cosine only) or `--retrieval hybrid`
(opt-in fusion with the keyword lists) sets how vault hits are ranked, for prefetch and the explicit bundle alike
([HERMES.md](HERMES.md#vault-retrieval)). Compare the two on one set:

```bash
quoth eval run SET --db SNAPSHOT --ledger LEDGER --retrieval dense --out dense.json --quiet
quoth eval run SET --db SNAPSHOT --ledger LEDGER --out hybrid.json --quiet
quoth eval compare dense.json hybrid.json
```

The receipt records `config.retrieval`. `--vault DIR` (the live vault root) adds per-hit
freshness (`live`) to the explicit hits, as the sidecar's `--vault` does; its cost shows as
`latency_ms.explicit_live`. The nightly gate scores with the serving default.

Targets:

- **In-process** (default): a sidecar built from `--db --ledger --state-db --episodes
  --owner-episodes --model`, or from `--fixture-dir` (a directory built by `eval fixture`),
  with the sidecar's own flags (`--evidence-budget`, `--episodes-prefetch`,
  `--owner-prefetch`, `--assistant-min-score`, `--owner-min-score`, the relevance gate and the
  reranker flags, `--retrieval`, `--vault`). The gate starts at the serving defaults (`--vault-min-cosine 0.53
  --vault-max-gap 0.15`), exactly as the sidecar serves; pass `--vault-min-cosine off
  --vault-max-gap off` to score without a gate. It embeds all accepted claims first and waits
  for background searches between rows. A missing reranker model stops the run (exit 2).
- **`--socket PATH`**: a live sidecar. Read-only, shares the loaded model, and runs with the
  sidecar's own gate and retrieval (recorded from `/v1/health`); gate flags other than the
  defaults, rerank, `--retrieval` and `--vault` flags are refused here.
  The evidence budget defaults to 30 seconds.

`--gold-drift` (needs `--db`) resolves expected vault paths against the snapshot with the
nightly gate's rules: a path renamed to exactly one current path is followed, a lost path
makes the row stale and removes it from vault scoring, and past the bound the run ends with
`status: gold_drift_excessive` (exit 3). A row's `asked_at` is the "today" its relative dates
("yesterday", "last month") resolve against (`config.asked_at: "relative dates"`); a row without it
uses the clock. `context` is recorded but not used yet (`config.context: "ignored"`).

### Claims gold

Claim ids belong to one ledger, and an owner's edit or a supersede makes a new claim, so a
row names an expected claim by an anchor instead:

```json
{"store": "claims", "match": {"claim": {"text": "Prefers oolong tea without sugar.", "id": 12,
                                        "subject_key": "pref.tea"}}}
```

`text` (required) is the claim's full text when it was labelled; `id` (its id in the ledger
it was labelled on), `subject_key` and `follow` are optional. At the start of a run each
anchor is resolved against the target ledger:

1. **The labelled claim**: the claim `id` when its text still equals `text` (case, spacing
   and final punctuation aside), else every claim with that text (nothing is deleted from a
   ledger, so an edited or superseded claim is still there), else the one accepted current
   claim of `subject_key`.
2. **Followed** as `follow` says:
   - `current` (default): forward through `superseded_by`, by edits and supersedes, to the
     claim that holds the slot now. It must be accepted and current.
   - `edits`: forward through the owner's edits only (rewordings of the same value), stopping
     at a supersede: the gold is the value as it was. A value that a newer fact replaced
     (accepted, superseded, never forgotten) resolves as `historical`; recall serves it as a
     past value on a past-intent turn ([LEDGER.md](LEDGER.md#past-values-what-was-it-before)).
     Use it for "what was X before" rows.
   - `none`: that exact claim, current or historical.
   The anchor then matches `claim:<id>` for this run. A `stale` anchor is not followed: the
   stale value is that exact claim. The `subject_key` fallback finds only the current value,
   so it applies to `current` anchors only.
3. **Otherwise unresolved**, with a reason: `not_found`, `ambiguous` (it leads to several
   claims), `pending`, `rejected`, `expired`, `forgotten`, `edited` (a `none` anchor on an old
   wording an edit replaced: never served), or `no_ledger`.

Unresolved gold is taken out of the row and reported apart, never counted as a miss. A row
left with no expected source is not scored (`rows_excluded`); a row that keeps other sources
is scored on them and loses `claims_judged` (`rows_partial`). The receipt's `claims_gold`
holds counts and row ids only: anchors and how many resolved, `by` (`id`, `text`,
`subject_key`), `followed` (`edit`, `supersede` steps), `unresolved` by reason, `historical`
(anchors resolved to a past value; only when there are any), and `stale` anchors found. An in-process run uses its own ledger; a `--socket` run resolves against
`--ledger DB` opened read-only (without it every anchor is `no_ledger`). The nightly suite
gate scores with an empty ledger: its anchors resolve `not_found`, so claims-only rows are
left out and the others are scored on their vault gold.

Gold that a supersede carried forward is the claim that holds the slot now. When the owner
labelled a value that has since changed (a city, a server name), the row then expects the
new value; `followed.supersede` shows how many anchors moved that way. A row that asks what
the value was before keeps it with `follow: edits`:

```json
{"store": "claims", "match": {"claim": {"text": "The build server is called anvil.", "id": 11,
                                        "follow": "edits"}}}
```

A past value injected under its current claim matches such gold like any claim, so it counts
as a hit (`injected_hit_rate`, `stores.claims.recall@k`).

### Metrics

All aggregate: overall and by `kind`, `origin` and `lang` (and by `split`, `abstain_reason`
and `hops` when any row sets them), per store (`claims`, `vault`, `owner`, `assistant`)
inside each block. `metrics.ci95` holds 95% Wilson intervals of the headline rates (vault
hit@5 and hit@10, injected hit rate, abstain_nonempty_rate): on a 50-row set an interval is
about ±8 points wide, which is what the set can tell apart.

| Metric | Definition |
|---|---|
| `stores.S.hit@k` (k 1, 3, 5, 10) | rows with an expected source in S where one is in S's top-k candidates |
| `stores.S.recall@k` | mean fraction of a row's expected S sources found in the top-k |
| `stores.S.mrr` | 1/rank of the first expected S source (0 past rank 10) |
| `stores.S.injected_hit_rate`, `injected_precision`, `injected_rate` | per store: expected source injected; share of injected S items that match; rows with any S injection |
| `injected_hit_rate` | answerable rows where an expected source is in the injected block |
| `injected_mrr` | 1/position of the first expected source in the injected block (claims, vault, owner, assistant order) |
| `injected_precision` | share of injected items matching an expected source (answerable rows with injection) |
| `judged_precision` | the same, over items whose rightness is known: vault items, claims on rows with `claims_judged`, and any matched item. An unlabelled claim or episode is unknown, not wrong. The sweep's objective uses it |
| `empty_rate` | rows with nothing injected |
| `abstain_nonempty_rate` | abstain rows that still got an injection (lower is better) |
| `stale_leak` / `stale_leak_items` | rows / items where a stale source was injected (must stay 0) |
| `stores.claims.history_rate` | rows where a past value was injected (the past path ran and found one); on a set of present-tense questions it is the detector's false-positive rate |
| `latency_ms.STAGE.{p50,p95,max}` | `wall` (harness), `total`, `claims_lexical`, `claims_history` (past-intent rows only), `vault`, `claims_dense`, `owner`, `assistant`, `live` (freshness of the injected hits), `explicit` (the explicit bundle), `explicit_live`; nearest-rank percentiles |
| `explicit.hit@k` (k 1, 3, 5, 10), `explicit.recall@10` | the explicit `evidence_bundle` (k 10) over rows with vault gold: an expected path in its top k; mean share of expected paths in the top 10 |
| `explicit.repeat_rate` | share of explicit hits whose note already appeared earlier in the same bundle |
| `explicit.changed_hits` | explicit hits marked `changed` since indexing (with `--vault`) |
| `groups.all@k` (k 5, 10), `groups.group_recall@10`, `groups.injected_all_rate` | all-of rows: every group's first vault hit within k; share of groups found in the top 10; every group in the injected block |
| `negative_leak_rate` | rows with judged negatives where one was injected (lower is better) |
| `stores.claims.judged_n`, `judged_precision`, `judged_items_mean` | rows with `claims_judged`: how many; the mean share of right claims among those injected, over judged rows with a claim injected (null when none was); claims injected per judged row |

`stores.vault.hit@5`, `hit@10`, `mrr` and `recall@10` are the nightly gate's metrics: the
gate scores with the same candidates and matching.

### Receipt

`--out FILE` (and stdout unless `--quiet`):

```json
{"schema": "quoth-eval-run/v1", "created_at": "…", "code": {"package": "quoth", "version": "…"},
 "set": {"schema", "sha256", "rows", "privacy", "fixture"},
 "config": {"mode", "model", "evidence_budget", "retrieval", "stores", "prefetch", "min_score", "gate", "k_candidates",
            "gold_drift", "rerank": {"model", "repo", "revision", "budget", "claims", "max_tokens"}},
 "status": "ok|gold_drift_excessive", "gold_drift": {"renamed", "stale", "ids"},
 "claims_gold": {"anchors", "resolved", "by", "followed", "unresolved", "rows_excluded", "rows_partial", "ledger",
                 "historical", "stale"}, "scored": 29,
 "metrics": {"overall", "by_kind", "by_origin", "by_lang"}, "explicit": {"calls", "rows", "hit@1", "hit@3",
             "hit@5", "hit@10", "recall@10", "repeat_rate", "changed_hits"},
 "latency_ms": {}, "statuses": {},
 "items": {"vault_hit@5": {"<id>": true}, "vault_hit@10": {"<id>": true}, "vault_rank": {"<id>": 2},
           "injected_hit": {"<id>": false}, "injected_rank": {"<id>": null},
           "abstain_injected": {"<id>": true}},
 "candidates": {"schema": "quoth-eval-candidates/v1", "rows": {"<id>": {
   "abstain": false, "answerable": true, "has_stale": false,
   "stores": {"vault": {"expected": 1, "items": [
     {"score": 0.61, "lexical": 0.5, "matched": 2, "match": [0], "pool": true, "injected": true,
      "note": 0, "named": true, "rerank": 0.93}]}}}}}}
```

Row ids are the per-row key. `candidates` keeps, per row and store, each candidate's score,
lexical coverage, which expected sources it matches (indices; `stale` when it matches a stale
source), whether it is in the live pool and whether it was injected: the input of `eval
sweep`. The harness refuses
to return a receipt that contains any question, expected path, hint or context text of the
set. `--detail-out FILE` writes per-row candidate ids, locators and scores (no text) with mode
0600; locators include note paths, so keep it private. A vault candidate's `note` is its note
as an index within the row (so `eval sweep` replays the one-hit-per-note rule without paths),
and `named` replays the gate's name rule.

### Trace export: `--trace-out`

`--trace-out FILE` writes one JSON line per row for caller tests (an assistant answering from
exactly what quoth gave it, without access to live state). It prints the same kind of privacy
warning as `--detail-out` and is written with mode 0600: it holds every question, recall block
and excerpt, so it stays on the host, never in Git.

```json
{"id": "q-017", "snapshot_id": "<sha256>", "quoth_version": "0.17.0",
 "settings": {"gate": {"vault_min_cosine": 0.53, "vault_max_gap": 0.15}, "retrieval": "hybrid",
              "evidence_budget": 1.5, "k_candidates": 10, "k_evidence": 3, "k_explicit": 10,
              "max_hits_per_note": {"prefetch": 1, "explicit": 2}},
 "query": "<text>", "lang": "ru",
 "prefetch_block": "<the exact <quoth-recall> text a live turn would inject>",
 "explicit": [{"locator": "PROJECTS/x.md:10-24", "note_date": "2026-03-02", "project": "PROJECTS",
               "live": "same", "text": "<excerpt>"}],
 "labels": {"answerable": true, "kind": "temporal"}}
```

`explicit` is the row's explicit `evidence_bundle` (`live` is null without `--vault`).

`--oracle FILE` (with `--trace-out`) joins a caller's oracle, hand-labelled decisive source
text, to the trace by row id: `FILE` is JSONL of `{"id": "<row id>", "oracle": <any JSON,
e.g. [{"locator", "text"}]>}`. The join goes to a separate private file (`--oracle-out`,
default `TRACE.oracle.jsonl`, mode 0600, with its own warning): each trace line plus `oracle`
(null when the file has no row for it) and `oracle_found`. The trace itself never holds oracle
text. stderr reports how many rows matched and how many oracle ids the run did not have.

### Compare and exit codes

`eval compare A B [--tolerances FILE]` checks B against A. Tolerances are data: a JSON object
`{"require_same_set": true, "max_lost_gold": 0, "metrics": {"<dotted path into the receipt>":
{"max_drop" | "max_rise" | "max_rise_ratio": number}}}` merged over the defaults
(`quoth.evals.DEFAULT_TOLERANCES`: vault hit@5, hit@10 and recall@10 may not drop, vault MRR
−0.02, injected hit and MRR −0.02, injected precision −0.05, abstain_nonempty +0.05,
stale_leak +0, claims hit@5 −0.02, lanes hit@5 −0.05, wall p95 +50 %). Lost gold = ids with
`vault_hit@10` true in A and false in B; ids listed in `excused_lost_gold` do not count
against `max_lost_gold` (the result lists them under `excused_lost_gold`).

**Paired tests.** Both receipts score the same rows, so `compare` also tests row by row over
the receipts' `items` (`quoth.evals.stats`) and reports them under `paired`:

| Test | Items | Method |
|---|---|---|
| `vault_hit@5`, `vault_hit@10`, `injected_hit` | per-row hit | exact McNemar: only rows that differ (`gained`, `lost`) count |
| `abstain_injected` | abstain rows that got an injection | exact McNemar; fewer is better |
| `vault_rr`, `injected_rr` | reciprocal rank of the first vault hit (`vault_rank`) / block position (`injected_rank`) | sign-flip permutation test on the mean paired difference: exact up to 16 differing rows, else 20,000 seeded samples |

Each test carries `p`, `significant` (`p < paired_alpha`, default 0.05, a tolerance-file
key) and `direction` (`better`, `worse`, `same`). They inform and never change the exit
code: the tolerances still decide. On a 50-row set one row is 2 points, so a 2–4 point
difference with `significant: false` is noise as far as the set can tell.

| Exit | `eval run` | `eval compare` | `eval validate` |
|---|---|---|---|
| 0 | scored | pass | valid |
| 1 | – | regression past a tolerance, or lost gold | invalid set |
| 2 | unusable input (set, target) | unreadable receipt or tolerances | – |
| 3 | gold drift excessive | not comparable: different set, or B not ok | – |

## Suites

A suite is one JSON file that lists sets and what each is for, so public and personal sets
run the same way against one target (a fixture, a snapshot, or a live sidecar):

```json
{"schema": "quoth-evalsuite/v1", "name": "personal", "fixture": "box",
 "tolerances": "tolerances.json",
 "sets": [
   {"id": "golden-v1", "path": "golden-v1.evalset.jsonl", "role": "regression"},
   {"id": "golden-v3", "path": "golden-v3.evalset.jsonl", "role": "quality"},
   {"id": "no-memory", "builtin": "no-memory", "role": "quality"},
   {"id": "tune", "path": "golden-v3.evalset.jsonl", "role": "tune", "split": "dev"}]}
```

- `path` is relative to the suite file (`~` and `$VARS` expand); `builtin` names a set
  shipped under `eval/sets/` (in the wheel too). A set runs only on a suite whose `fixture`
  equals its manifest's, or when its manifest says `any`.
- `split` scores one split's rows (as `eval run --split`). Drafts and rejected rows are
  never scored.
- Roles:

| Role | Use | Fails `suite compare` when |
|---|---|---|
| `smoke` | plumbing (the hash fixture in CI) | a tolerance fails, as `regression` |
| `regression` | guards: lost gold, stale leaks, floors | a tolerance fails (`eval compare`) |
| `quality` | capability numbers, with intervals and the smallest detectable change | a paired test on vault hit@10, injected hit, abstain injections or all@10 is significantly worse, or a stale value leaks |
| `tune` | the rows `eval sweep` may tune thresholds on | never compared |

```sh
quoth eval suite validate eval/suites/public.json
quoth eval suite run eval/suites/public.json --fixture-dir /tmp/quoth-fixture --out /tmp/a
quoth eval suite compare /tmp/a /tmp/b --suite eval/suites/public.json
```

`suite run` writes `<id>.receipt.json` per set and `suite.json` (role, status, headline
metrics and intervals per set; ids and aggregates only); it exits 3 if a set's run is not
`ok`. `suite compare` exits 0 pass, 1 fail, 3 incomparable (a set missing on one side, or a
receipt not comparable). The shipped `eval/suites/public.json` pairs the fixture set
(`smoke`) with the no-memory set (`regression`).

**How much a set can tell.** The smallest change of a hit rate a paired test detects (80%
power, alpha 0.05) depends on the rows and on how many of them differ between the two
runs; `eval compare` reports it as `mde` per McNemar test. With 10% of rows differing:
about 12 points at 50 rows, 7 at 150, 5 at 300, 3 at 900. So personal sets of about 50 rows
are regression guards; claims of 2–3 point gains need a much larger set (the [public
benchmark](#public-benchmark-evalbench)) or the same direction across several sets.

**The no-memory set** (`builtin: no-memory`, [card](../eval/sets/no-memory/CARD.md)): 120
messages in English and Russian that need no recall (chit-chat, general knowledge, code and
writing tasks, questions about the assistant). Every row abstains, so its
`abstain_nonempty_rate` is the false-injection rate on any vault. Read it next to an
answerable set: a gate that never injects scores perfectly here.

### Personal suite

Your own sets (converted with `eval convert`, so their fixture is `private`) go in a suite
file kept with them, outside any repository;
[`eval/suites/personal.example.json`](../eval/suites/personal.example.json) shows one: the
real-questions set as `regression`, a golden set's test split as `quality` and its dev split
as `tune`, plus the built-in no-memory set as `regression`. The same file drives the nightly
gate (`refresh-nightly --suite`, [below](#the-nightly-suite-gate)) and a pytest hook:

`tests/test_personal_suite.py` (marker `personal`) scores the suite on one snapshot exactly
as the nightly gate scores each side (`evals.suite.run_suite_on_snapshot`: in-process,
vault store only, every evidence call awaited, gold drift against the snapshot; tune sets
skipped). It runs only when its variables are set and skips otherwise:

| Variable | Meaning |
|---|---|
| `QUOTH_PERSONAL_SUITE` | the suite file (required) |
| `QUOTH_PERSONAL_DB` | the frozen snapshot or serving pointer to score (required) |
| `QUOTH_PERSONAL_BASELINE` | optional: an earlier suite-run directory; the run must `suite compare` to it with exit 0, by the nightly gate's rules (latency not gated) |
| `QUOTH_PERSONAL_OUT` | optional: keep a copy of this run there, the baseline of a later run |
| `QUOTH_PERSONAL_MODEL` | optional: embedding model (default `bge-m3`) |

A baseline can also be the `candidate/` directory of a nightly `SWITCH`
(`<receipts>/suite-runs/<receipt id>/candidate`): that run scored the snapshot now served.
Outputs go to pytest's temporary directory; the test prints set ids, roles and aggregates
only. Run it in the Docker image with the real model, the code under test mounted over the
installed package (replace the `/path/to/...` placeholders with your own directories):

```sh
docker run --rm --entrypoint python \
  -v "$PWD/src:/src:ro" -e PYTHONPATH=/src \
  -v "$PWD/tests:/app/tests:ro" -v "$PWD/pyproject.toml:/app/pyproject.toml:ro" \
  -v "$PWD/eval:/eval:ro" \
  -v quoth_quoth-models:/models:ro -e QUOTH_MODEL_CACHE=/models \
  -v /path/to/personal-sets:/personal:ro \
  -v /path/to/snapshot-dir:/snapshot:ro \
  -v /path/to/baselines:/baselines \
  -e QUOTH_PERSONAL_SUITE=/personal/suite.json \
  -e QUOTH_PERSONAL_DB=/snapshot/serving.db \
  -e QUOTH_PERSONAL_OUT=/baselines/next \
  -e QUOTH_PERSONAL_BASELINE=/baselines/previous \
  quoth:017 -m pytest -q -s -p no:cacheprovider -m personal tests/test_personal_suite.py
```

Leave out `QUOTH_PERSONAL_BASELINE` on the first run. Code run from a mounted `src/` finds
built-in sets (`"builtin": "no-memory"`) in the `eval/` directory beside it, hence the
`/eval` mount. The snapshot directory must hold the
snapshot's `.manifest.json` too. Without the `QUOTH_PERSONAL_*` variables (as in CI and a
plain `uv run pytest`) the test is skipped.

## Relevance gate and `eval sweep`

Without a gate, prefetch injects the top 3 vault hits and up to 6 claims whatever their
score, so a question with nothing relevant still gets a full block. The relevance gate
(`quoth.relevance`) judges every candidate in a turn's pool (the 10 best vault hits, up to 12
claims by meaning and 12 by words) and injects the best that pass. It never changes
retrieval or the candidate lists, so `hit@k` and the nightly gate are unaffected. The
serving default (`recall_defaults.GATE`) is a vault floor of 0.53 and a gap of 0.15; every
other rule is off. On the golden sets against a real snapshot no cosine or rerank floor
separated unanswerable rows from answerable ones without losing answers, so the default
stays conservative and the block's status line ("none above the relevance floor") carries
the rest of the signal.

**Scores.** Vault evidence is dense-only: a hit carries its cosine to the query (normalized
vectors). Cosine is an absolute similarity, so one floor means the same thing for every
query, but its level shifts with query length and language; the gap to the turn's top hit is
the query-relative signal. Meaning-matched claims carry their cosine; word-matched claims have
none.

**Words.** `lexical` is the share of the query's content words found in the item's injected
text (a vault hit's 360-character excerpt, a claim's text), `matched` how many. Words are
casefolded (ё read as е); function words of en, ru, pt and de (Russian pronoun, relative and
auxiliary forms included), conversational filler and 1–2 letter words are dropped; a word
loses one inflection ending and is cut to 6 letters; numbers stay whole. The same measure
selects word-matched claims: a claim needs at least one of the query's content words.

**Rules.**

| Flag | Effect | Reason when it decides |
|---|---|---|
| `--vault-min-cosine X` (default 0.53) | drop vault hits under X | `below_floor` |
| `--vault-max-gap X` (default 0.15) | drop vault hits more than X below the turn's top hit | `gap` |
| `--vault-lexical-rescue X` | a hit with this share of the query's words (at least 2) passes anyway; needs one of the two above | `lexical` |
| `--vault-short-terms N` (default 1), `--vault-short-min-cosine X` (default 0.60) | a query of at most N content words is short: its vault hit must also hold one of its words or reach cosine X; set both or neither | `short_query` |
| `--claims-min-cosine X` | a meaning-matched claim needs this cosine | `cosine` / `below_floor` |
| `--claims-min-lexical X` | a word-matched claim needs this share of the query's words | `lexical` / `weak_words` |

Every flag takes `off` to turn its rule off. A vault hit that passes neither rule fails;
one no rule touches passes `cosine`. An item without a score passes (`unscored`). A claim's
gate score is its cosine in the turn's meaning pool only, so a dry run with deeper candidates
judges it exactly as a live turn does. A dropped slot is refilled by the next pool candidate
that passes; when no vault candidate passes, the block says so in one line instead of a vault
section. `/v1/health` reports the thresholds and `vault_on`/`claims_on` under
`relevance_gate`.

**Sweep.** `eval sweep` replays `relevance.Gate` on a receipt's candidates exactly as the
sidecar would (judge the pool, inject the best that pass) and scores each config with the
harness metrics. Its time budgets default to the sidecar's (`--evidence-budget 1.5`,
`--rerank-budget 0.8`). Ranked metrics count an
expected source only if it passes the gate. Default grids: vault floors in 0.01 steps over the
recorded scores × gaps (off, 0.02–0.2) × rescues (off, 0.5, 0.75, 1.0); claim floors in
0.01 steps × word shares (off, 0.25–1.0); then the 5 best of each combined.
`--vault-cosines`, `--vault-gaps`, `--vault-rescues`, `--claims-cosines`, `--claims-lexicals`
override a grid (comma lists, `none` = off). No grid sweeps the short-query rule: every
config, vault, rerank or claims, keeps the reference's (the serving default's when the
reference has none; receipts from before 0.18 lack the query's word count, so a replay of
one skips that rule). Vault configs also keep the reference's claims rules, and claims
configs its vault rules, so a claims pick never silently turns the vault floor off.

**Reference.** Configs are judged against the gate that already runs. By default
(`--reference live`) that is each receipt's recorded gate (`config.gate`, what the run
served with), else the serving default (`recall_defaults.GATE`). A config is eligible
when, against the reference, the injected hit rate and the vault's and claims' injected hit
rates each lose at most `--max-loss` (default 0.01), abstain_nonempty_rate rises by at most
`--max-loss`, and it loses at most `--max-lost-hits` (default 0) answerable rows the
reference injects. The recommendation maximizes injected precision + (1 −
abstain_nonempty_rate), then hits, then keeps the most items and sets the fewest
thresholds, and it must beat the reference on the first three: when nothing does, the
table says to keep the live gate and `recommended` is null. `--reference none` judges
against no gate with no lost-row limit (the sweep up to 0.18.0); the no-gate row is
reported either way. A receipt run with the gate off records no gate, so it is judged
against no gate too: score the receipt with the gate you serve.

**Several receipts.** `eval sweep R1 R2 …` (or `NAME=PATH`; a bare path is named by its
file name) scores each config on every receipt against that receipt's reference. A config
is eligible only when it is eligible on each receipt, and configs rank by the objective on
the pooled rows. A pick tuned on one golden set can lose answers on another or raise
false injection on the no-memory set; sweep them together, the no-memory set included.
The table and `sets` in the JSON give each receipt's reference and recommended metrics
(`lost_hits`, `gained_hits` against the reference); with several receipts each config also
carries its verdict per receipt under `sets`.

The table shows the vault floor curve, the best eligible configs (under the no-gate and
the live rows) and the recommended sidecar flags (every threshold that differs from the
serving default, `off` included); `--out` writes every config as JSON
(`quoth-eval-sweep/v2`) and `--format json` prints it. Output holds configs and aggregates
only.

```sh
uv run quoth eval fixture --out /tmp/quoth-fixture
uv run quoth eval run eval/public/set.jsonl --fixture-dir /tmp/quoth-fixture \
    --episodes-prefetch on --gold-drift --out /tmp/run.json --quiet
uv run quoth eval sweep /tmp/run.json --out /tmp/sweep.json
# Check a pick: the same run with the flags, then compare.
uv run quoth eval run eval/public/set.jsonl --fixture-dir /tmp/quoth-fixture \
    --episodes-prefetch on --gold-drift --vault-min-cosine 0.55 \
    --out /tmp/gated.json --quiet
uv run quoth eval compare /tmp/run.json /tmp/gated.json
```

For your own data, run `eval run SET --socket "$QUOTH_HOME/quoth.sock" --db SNAPSHOT
--gold-drift` against the live sidecar for each golden set and the no-memory set, sweep the
receipts together (`quoth eval sweep golden=g.json regression=r.json no-memory=n.json`),
and set the chosen flags on `quoth sidecar` only when it recommends one.

## Reranker

Cosine between two separately embedded texts often does not separate relevant from
irrelevant notes well. A cross-encoder reads the query and one passage together and scores
the pair. `quoth.rerank` runs `BAAI/bge-reranker-v2-m3` (multilingual) through ONNX Runtime
on CPU. It is not part of the index contract: no score is stored in a snapshot.

| `--rerank-model` | Files | Download |
|---|---|---|
| `bge-reranker-v2-m3-int8` (recommended) | `onnx/model_int8.onnx` (int8 dynamic quantization) + tokenizer | about 0.59 GB |
| `bge-reranker-v2-m3` | `onnx/model.onnx` + `onnx/model.onnx_data` (fp32) + tokenizer | about 2.29 GB |
| `hash-rerank` | none: hashed character 3-grams, deterministic and non-semantic (tests only) | – |

The files come from the `onnx-community/bge-reranker-v2-m3-ONNX` export, pinned at revision
`6f5ff65298512715a1e669753bc754d2bc8f367b`, and live under
`$QUOTH_MODEL_CACHE/onnx-community/bge-reranker-v2-m3-ONNX/`. Every file's sha256 is pinned in
`quoth.rerank`; a download and every load verify them, and a missing or changed file refuses
to load (`reranker.status: unavailable`). Nothing downloads unless asked:

```sh
quoth models fetch --no-embedder --reranker bge-reranker-v2-m3-int8   # fetch once, verified
quoth rerank check                      # verify, load, score 3 public pairs, print timings
```

It prints the load time and the latency of 3 pairs, short (`ms_3_pairs`) and filled to the
token limit (`ms_3_pairs_full`). Each pair is the query and what the reranker reads of the
hit: the note title and heading path, as the embedder sees them, then the chunk text (up to
1,200 characters), truncated together to `--rerank-max-tokens` (default 512). The score is
`sigmoid(logit)`, 0..1. Threads follow the CPU quota like BGE-M3 (`QUOTH_EMBED_THREADS`
overrides). Loaded, either variant adds up to about 1.5 GB of peak memory to the sidecar.

Why the context: on a full real-vault snapshot (golden-v1 and golden-v3, dense pool of 10,
one hit per note), reranking the bare injected excerpt (360 characters) put the gold note among the top 3
less often than cosine order (golden-v1 0.714 vs 0.755, golden-v3 0.648 vs 0.833). With the
title, heading and chunk it put it there more often (0.816 and 0.889 reranking all 10; 0.837
and 0.870 reranking the top 5). Each set gains 3 rows, which is not yet significant (exact
McNemar p 0.51 and 0.38), so a rerank rule stays opt-in until a sweep on the serving machine
picks one. Cost: 10 pairs at 512 tokens take about 1.5 s on 4 cores, 5 pairs about 0.75 s.

**On a turn.** The sidecar loads the reranker in the background after BGE-M3's warm-up
(`reranker.status`: `loading`, `ready`, `unavailable`). It scores on its own worker thread, so
the next turn's evidence search never waits behind it: first the hits the turn reranks, then
(with `--rerank-claims`) the claims in its pool, then a dry run's deeper candidates. The turn
waits at most `--rerank-budget` seconds (default 0.8), never past the evidence budget, then
cancels the job. `status.rerank`: `ok`; `partial` (vault scores arrived, claims or deeper hits
did not); `slow`; `busy` (the previous turn's job is still finishing); `loading`,
`unavailable`, `error`; `skipped` (nothing to score); `off` (a score-only live turn). In every
case but `ok` and `partial` the turn keeps its vault hits under the cosine rules: reranking can
cost a turn its rerank decision, never its evidence. Without a rerank threshold the reranker
is score-only: dry runs score, live turns do not.

**Rules.**

| Flag | Effect | Reason |
|---|---|---|
| `--vault-min-rerank X` | drop vault hits under this score | `rerank_floor` |
| `--vault-max-rerank-gap X` | drop hits more than X below the turn's best score | `rerank_gap` |
| `--vault-rerank-widen N` | rerank the top N hits by cosine and serve the best 3 by score | – |
| `--claims-min-rerank X` | a scored claim needs this score | `rerank` / `rerank_floor` |

When every vault hit the turn reranks has a score, these decide instead of the cosine rules
(no lexical rescue); a passing hit gets `rerank`. The turn then injects only from the hits it
reranked (the top 3, or the widen), so a slot is never refilled by a hit no rerank rule
judged. An unscored claim keeps the claim rules.
Every rerank flag needs `--rerank-model`; the sidecar and `eval run` refuse them alone.

**Sweep.** On a receipt with rerank scores, `eval sweep` adds vault rerank configs (floors
0.001–0.9 × gaps off/0.2–0.95 × widens off/5/10, a widen only up to the run's
`--k-candidates`) and claim rerank floors, with the same constraints and objective. When the
pick is a rerank config it also names the cosine fallback for turns without scores.
`--vault-reranks`, `--vault-rerank-gaps`, `--vault-rerank-widens`, `--claims-reranks` override
the grids. Each scored candidate records its scoring time (`rerank_ms`); the sweep replays the
live `--rerank-budget` and `--evidence-budget` on those times, and a config whose p95 scoring
time exceeds the budget is not eligible (`over_budget`). Score on the machine that serves, so
the times reflect its CPU.

To choose rerank thresholds: run the sidecar score-only (`--rerank-model
bge-reranker-v2-m3-int8 --rerank-claims`), wait for `reranker.status: ready`, run `eval run
--socket` at a quiet hour (dry runs hold the single rerank worker), check that
`statuses.rerank` is `ok` for every row, sweep, and set the pick plus its cosine fallback.

## Public fixture: `eval/public/`

Synthetic text only:

- `vault/`: ten notes (English plus one Russian), indexed by the normal ingest and embed path;
- `ledger-seed.jsonl`: accepted, pending and rejected claims plus knowledge-update chains;
- `telegram.jsonl`: Hermes messages; `eval fixture` writes them into a Hermes-shaped
  `state.db` and ingests both lanes (a scheduled-run row and a too-short reply are dropped);
- `set.jsonl` and its manifest: 29 rows covering every kind, including follow-ups with
  `context`, knowledge updates with `stale`, unanswerables and lane rows;
- `claims.jsonl` and its manifest: 10 claims-gold rows on the seed, all `claims_judged`: an
  anchor found by id, one by text under a foreign id, one by `subject_key` after a rewording,
  two followed past a supersede, a stale anchor, two vault rows where no claim is right
  (so CI covers resolution and judged precision), three "what was it before" rows
  (`h01`–`h03`, tag `history`: the old value with `follow: edits` plus the current one) and
  one past-intent false positive (`f01`, "Before I go, …": the old value as a `none`
  negative, so `negative_leak_rate` shows a wrongly served past value). The `public` suite
  runs it as `claims`.

```sh
uv run quoth eval fixture --out /tmp/quoth-fixture      # hash-ngram, no model files
uv run quoth eval run eval/public/set.jsonl --fixture-dir /tmp/quoth-fixture \
    --episodes-prefetch on --gold-drift --out /tmp/run.json --quiet
uv run quoth eval compare /tmp/run.json /tmp/run.json
```

`hash-ngram` is not a semantic model, so fixture numbers check plumbing, not quality. CI runs
the fixture in `tests/test_evals.py` and against the installed wheel in `scripts/ci_smoke.py`.

## Public benchmark: `eval/bench/`

The public fixture checks plumbing; the benchmark measures quality at a size where a few
points mean something ([card](../eval/sets/bench/CARD.md)):

- `eval/bench/vault/`: 72 notes of one fictional person, English and Russian, in 25 topic
  clusters with deliberate look-alikes (two trips to one country, an old and a new plan). A
  vault-only fixture: `eval fixture` builds its ledger and lanes empty.
- `eval/sets/bench/set.jsonl`: 539 v2 rows, 416 answerable (47 all-of group rows, 78 with
  judged negatives, 41 paraphrases) and 123 abstain (`not_in_vault`, `false_premise`,
  `near_miss`), about half in each language. Split by cluster, 42% `dev` and 58% `test`; no
  note is used in both splits. Labels were checked blind by a second model instance (99.8%
  agreement); `SPOTCHECK.md` holds 40 rows for a human review.
- `eval/suites/bench.json`: the test split as `quality`, the dev split as `tune`, and the
  no-memory set as `regression`.

```sh
quoth eval fixture eval/bench --out /tmp/bench --model bge-m3     # needs the dense extra
quoth eval suite run eval/suites/bench.json --fixture-dir /tmp/bench --out /tmp/bench-a
# change a flag, run again into /tmp/bench-b, then:
quoth eval suite compare /tmp/bench-a /tmp/bench-b --suite eval/suites/bench.json
```

Tune gate thresholds with `eval sweep` on a `--split dev` receipt and report the test split.
With BGE-M3 the test split gives vault hit@10 0.99 and MRR 0.95 (near the ceiling on a vault
this small), injected hit rate 0.67, and false injection on 42% of abstain rows: 10% of
`not_in_vault`, 60–70% of `false_premise` and `near_miss`. A paired test on the test split
detects about 6 points of injected hit rate. `tests/test_bench_set.py` checks the floors
(size, balance, split purity, every note referenced) and runs the fixture with `hash-ngram`.

## Online measurement: the prefetch log

`quoth sidecar … --prefetch-log DIR [--prefetch-log-days 30]` (off when omitted) appends JSON
lines to `DIR/prefetch-YYYY-MM-DD.jsonl` (UTC, mode 0600, directory 0700). Each real
(non-dry-run) prefetch writes one turn record when it returns:

```json
{"type": "prefetch", "ts": "…", "v": "0.17.0", "session": "<sha256(session_id)[:16]>",
 "query_sha256": "…", "query_len": 42, "snapshot_id": "<sha256>", "retrieval": "hybrid",
 "gate": {"vault_min_cosine": 0.53, "vault_max_gap": 0.15, "…": null},
 "stores": {"claims": [{"id": 12, "score": 0.71, "via": "dense", "pool": true, "gate_score": 0.71,
                        "lexical": 0.5, "passed": true, "gate": "off", "injected": true}],
            "vault": [{"locator": "PROJECTS/x.md:3-9", "score": 0.58, "via": "dense+bm25", "named": false,
                       "pool": true, "lexical": 0.5, "matched": 2, "passed": true, "gate": "cosine",
                       "injected": true}],
            "owner": [{"locator": "hermes:S:M", "score": 0.66, "injected": true}]},
 "status": {"vault": "ok", "owner": "ok", "assistant": "off"},
 "live": {"stats": 3, "hashes": 0, "unchecked": 0},
 "ms": {"claims_lexical": 0.4, "vault": 41.0, "claims_dense": 0.2, "live": 0.1, "owner": 12.1, "total": 55.3}}
```

`snapshot_id`, `retrieval` and `gate` bind a turn to the snapshot and the settings it was
served with, so it can be replayed. `live` is the freshness check of the injected hits (with
`--vault`).

**Late-tail events (record-only).** Every authored live turn gets a request id (`req`) before
anything is submitted, and its vault job a job id (`job`). The turn and its job write separate
lines, joined by id, never by their position in the file (a job can finish before its turn
returns, or long after). Nothing is ever injected late, no extra search or rerank runs for the
log, and the gate, budget and answer are the same with the log on or off. Every line carries
`inst` (the process instance) and `ts` (UTC, to join across files); the `*_ms` fields of one
request are monotonic milliseconds from its start, in one process.

```json
{"type": "instance", "ts": "…", "v": "0.17.0", "code_sha256": "98dfd4056b7f7e91", "pid": 4242,
 "python": "3.13.16", "schema": "quoth-prefetch-log/2", "inst": "f5034bcb77314230"}
{"type": "start", "ts": "…", "req": "79ff4391b8b04d16", "v": "0.17.0", "code_sha256": "98dfd4056b7f7e91",
 "session": "…", "query_sha256": "…", "query_len": 17,
 "config": {"gate": {"vault_min_cosine": 0.53, "vault_max_gap": 0.15, "…": null}, "retrieval": "hybrid",
            "model": "bge-m3", "k_evidence": 3, "k_claims": 6, "vault_pool": 10, "claim_pool": 12,
            "evidence_budget_ms": 1500.0, "per_note": 1, "rerank": null, "lanes": {"owner": true}},
 "config_sha256": "d9c594986bd135c5", "inst": "…"}
{"type": "submitted", "ts": "…", "req": "79ff…", "job": "975ae8ebbe614af4", "submitted_ms": 0.51, "inst": "…"}
{"type": "wait", "ts": "…", "req": "79ff…", "job": "975a…", "wait_ms": 0.61, "budget_ms": 1500.0,
 "deadline_ms": 1500.61, "deadline_ts": "…", "inst": "…"}
{"type": "prefetch", "…": "the turn record above", "req": "79ff…", "job": "975a…", "returned_ms": 1503.6,
 "wait_end_ms": 1503.5, "config_sha256": "d9c5…", "inst": "…"}
{"type": "busy", "ts": "…", "req": "0277267f943c4e13", "job": null, "busy_job": "975a…", "inst": "…"}
{"type": "done", "ts": "…", "req": "79ff…", "job": "975a…", "outcome": "normal", "completed_ms": 2108.7,
 "snapshot_id": "<sha256>", "raw_n": 3, "candidates": ["A.md:1-4", "B.md:1-4", "C.md:1-4"],
 "claims_dense_n": 0, "decision": "computed", "would_inject": ["A.md:1-4", "B.md:1-4"],
 "would_inject_n": 2, "passed_n": 2, "inst": "…"}
{"type": "counters", "ts": "…", "reason": "close", "dropped": 0, "errors": 0, "written": 9, "queued": 0,
 "jobs_started": 1, "jobs_completed": 1, "jobs_censored": 0, "in_flight": 0,
 "unjoined_completions": 0, "completed_before_return": 0, "untracked": 0, "inst": "…"}
```

| Line | When | Key fields |
|---|---|---|
| `instance` | once per sidecar process | `code_sha256` (the loaded package's sources, apart from the version label), `pid`, `python` |
| `start` | the turn began, before any submission | `config` (gate, retrieval, k, pools, budgets, reranker, lanes) and its `config_sha256`, `code_sha256`, `v` |
| `submitted` | its vault job was started | `job`, `submitted_ms` |
| `busy` | instead of `submitted`: the previous job still runs, **no job is started** | `busy_job` (the running job) |
| `wait` | the turn began waiting for the job | `wait_ms`, `budget_ms`, `deadline_ms` (the effective deadline), `deadline_ts` |
| `prefetch` | the turn returned (main return) | the turn record, plus `req`, `job`, `returned_ms`, `wait_end_ms`, `busy_job` |
| `done` | the job finished, exactly once per job | `outcome` and the fields below |
| `counters` | every 300 s and at close | the logger's own losses and the job tracking |

`done.outcome` is `normal`, `exception` (with `exc_type`, the type name only, never the
message) or `censored` (`censored_reason: shutdown`, `running_ms`: still running when the
sidecar closed; a job that finishes after that writes nothing more). A normal `done` holds
`snapshot_id`, the snapshot **the job's lease searched** (not the pointer when it finished),
`raw_n` (hits returned), `candidates` (the pool's locators) and the counterfactual
post-gate decision, made with the turn's own gate, k and pool by the same `judge_vault` and
`vault_pick` the turn uses: `would_inject` (locators) and `would_inject_n`. When the turn's
full decision would rerank its vault hits (a reranker with vault rerank rules), a job never
has those scores: `decision` is then `unknown` (`unknown_reason: rerank_not_computed`,
`would_inject: null`), and no cosine-only pick is offered in its place. Dense claims are
counted (`claims_dense_n`), not judged. On time, `would_inject` equals what the turn injected.

`counters`: `dropped` (lines lost to a full queue), `errors` (lines that failed to encode or
write), `in_flight` (jobs not yet done), `unjoined_completions` (done, but their turn never
logged a return), `completed_before_return`, `jobs_started|completed|censored`. They are
written by the writer thread itself, so a full queue cannot drop them; an instance with no
`close` line ended without a clean shutdown.

It also writes one line per `evidence_bundle` and `episode_search` tool call (`{"type": "tool",
"tool", "session", "k", "who", "results": [locators]}`) and one per skipped injected turn
(`{"type": "skip", "reason": "not_authored"}`). No query, excerpt or claim text is logged
(tests check the encoded bytes); the query hash is unsalted and locators carry note paths, so
treat the log as private. Writes go through a bounded queue to one thread and are never
fsynced; a full queue or an I/O error drops the record (counted, warned once), so a turn is
never slowed. The counterfactual decision is built on the writer thread, not on the request
or the evidence worker. Files older than `--prefetch-log-days` are pruned when a new day's
file opens.

`quoth eval online --log DIR [--days N] [--since T] [--until T] [--max-turns N]` reads it:
turns, sessions, injected rate per store, empty-recall rate, probable-miss rate (a search tool
call in the same session after a turn and before the next one), score distributions,
statuses, query length and latency p50/p95 per stage. Aggregates only. `--since` and
`--until` (ISO-8601, UTC when no zone; `--until` exclusive) and `--max-turns` (the first N
authored turns from `--since`) bound the window; the aggregate then covers the window's turns.
Two joins answer the host questions:

- **`explicit_join`**: each `evidence_bundle` call is joined to the last prefetch of its
  session, note by note (a locator's path). `rate.injected` / `passed_not_injected` /
  `pooled_not_passed` / `candidate_not_pooled` / `never_candidate` are the share of calls that
  returned at least one such note; `rate.pooled_not_injected` (the turn had judged the note but
  did not inject it) and `rate.never_pooled` (the turn's pool never had it) separate a ranking
  or gate miss from a retrieval miss. `notes` counts the result notes per class.
- **`late_tail`**: the window report. Each turn of the window (a `start` line) is joined by id
  to its events wherever they are in the files read, so a job started in the window and
  finished after it is reconciled (`jobs.completed_after_window`), and a missing line is
  counted, never dropped from a denominator:

| Field | Meaning |
|---|---|
| `source`, `window` | the files and record counts read; the bounds asked for, the first and last turn, whether `--max-turns` cut it |
| `turns`, `status` | authored turns and their vault status (`ok`, `slow`, `busy`, `unavailable`, `missing_return`) |
| `strata` | turns per `v` × `code_sha256` × `config_sha256` × searched `snapshot_id` |
| `jobs` | jobs started, `outcomes`, `exception_types`, `completed_after_window` |
| `missing`, `duplicates`, `logger` | turns without a `prefetch`, `wait` or `done` line; repeated lines; the summed last `counters` per instance (`dropped`, `errors`, `in_flight`, `unjoined_completions`, `instances_closed`) |
| `slow` | slow turns: `completion_minus_deadline_ms` (p50/p90/max) and `bins_ms` (0–500, 500–1000, 1000–1300, 1300–1500, over 1500 ms after the effective deadline) |
| `busy` | busy turns, how many name the running job, and how many of those jobs are in the window |
| `budgets` | per budget 1.5, 2.0, 2.5 and 2.8 s over the slow turns (`denominator_slow_turns`): `fit` (done within the budget of the wait start), split into `admissible_nonempty` (the gate would have injected something; `…_within_client_deadline`: and the turn would still have returned inside 3 s), `empty_raw`, `empty_post_gate`, `unknown`; and `not_fit`, `exception`, `censored`, `missing` |
| `durations_ms` | request (`returned_ms`) and job (done − submitted) p50/p90/max; `headroom_to_client_deadline` (3000 − request ms: p50, p10, min) and `over_client_deadline` |
| `explicit_overlap` | for ok turns (injected notes) and slow turns (would-inject notes): how many were followed by an `evidence_bundle` call in the same session before its next turn, and how many of those returned one of the notes |

The overlap is a descriptive join, captioned as such in the report: the next explicit search
may look for something else than the turn did, so it is not answer quality nor the usefulness
of an answer. Zero `admissible_nonempty` cases mean too little data, not that there is no
problem, and no budget is safe because this report shows it fits: the measurement never
changes the production budget.

## Mining real questions

The prefetch log can say *that* a turn probably missed, never *what* was asked. To turn real
misses into eval rows, the sidecar can keep the question text of likely misses, and the
owner reviews each one. It is off by default.

`quoth sidecar … --capture-misses DIR [--capture-misses-window 180] [--capture-misses-days 30]
[--capture-misses-max 500]`

**What is captured.** Only an authored live turn (the owner's own words: `prefetch_query`
text, capped as for the search) that the assistant follows, in the same session, with its own
memory search (an `evidence_bundle` query; a path fetch or a dry run does not count) within
the window and before that session's next prefetch. A turn nobody authored (a kanban wake, a
cron delivery) closes the window. `signal` says what the turn did:

| `signal` | The turn |
|---|---|
| `searched_after_empty` | injected no vault evidence: the pool was empty, or the vault was late, busy or unavailable (`vault_status`) |
| `gate_rejected_pool` | injected no vault evidence though the pool had candidates: every one failed the relevance gate |
| `searched_despite_injection` | injected vault evidence and the assistant still searched: possibly the wrong notes |

A candidate holds an id, the time asked, the signal, the question, the injected locators and
paths, the claims and lane excerpts injected (ids and counts, noted apart from the vault),
the vault status and pool counts, the assistant's search queries (up to 3) with the top 5
paths each returned (candidate gold for the reviewer), the snapshot id and the quoth version.
Never the assistant's reply and never excerpt text.

**Privacy.** The question text stays on the host: one file, `DIR/misses.jsonl`, mode 0600 in
a 0700 directory (wider modes are repaired at start; a symlinked directory is refused), and
nothing sends it anywhere. The prefetch log stays text-free, and receipts still hold ids and
aggregates only. Identical questions (case and spacing aside) merge into one candidate
(`seen` counts the repeats); candidates older than `--capture-misses-days` are pruned and at
most `--capture-misses-max` are kept. The request path only updates a bounded in-memory map
(256 sessions) and queues a record; one background thread writes the file under an advisory
lock it shares with `eval review`. A full queue or an I/O error drops the candidate, so a turn
is never slowed or broken.

**Review.** `quoth eval review DIR --out real-misses.jsonl [--db SNAPSHOT]` walks the pending
candidates in a terminal (plain prompts on stdin). Each shows the signal, the question, what
was injected and the paths the searches returned, numbered:

| Answer | Effect |
|---|---|
| `1` or `1,3` or `PROJECTS/x.md` (numbers and paths, comma-separated) | the gold notes; with more than one, it asks whether all are needed (`groups`) |
| `a` | an abstain row: pick the `abstain_reason` |
| `e` | edit the question text first (the row is then `review: edited`) |
| `r` | reject: removed from the queue, text included |
| `s` / `q` | skip (stays queued) / quit |

It then asks the `kind` (default `fact`, `unanswerable` for abstain rows) and `lang` (a guess
from the script). With `--db`, every gold path must exist in that snapshot. An accepted row is
appended to the set at once (created with its manifest when new, always `private`; a public
set is refused) and the candidate leaves the queue:

```json
{"id": "miss-3f2a…", "question": "…", "lang": "en", "kind": "fact", "origin": "real_user",
 "asked_at": "2026-10-30T09:00:00.000+00:00",
 "expect": {"abstain": false, "sources": [{"store": "vault", "match": {"path": "PROJECTS/x.md"}}]},
 "tags": ["mined:miss-capture", "signal:searched_after_empty"],
 "provenance": {"author": "owner", "review": "accepted", "created_at": "…", "reviewed_at": "…",
                "mined_from": "miss-capture:searched_after_empty"},
 "meta": {"snapshot_id": "<sha256>", "quoth_version": "0.17.1"}}
```

`quoth eval review DIR --stats` prints counts only (pending, by signal, merged repeats, oldest
and newest): no question, query or path.

## Labelling claims gold

Prefetch injects accepted claims next to the vault hits, but a set says whether they are
right only where its rows name the expected claims. To add them to an existing set, a helper
proposes candidates and the owner confirms each one; nothing is ever confirmed by itself.

**Propose.** `quoth eval label-claims SET --ledger LEDGER --out NEWSET [--model bge-m3 |
--lexical] [--top 5] [--min-score X]` reads the ledger's accepted current claims (opened
read-only) and scores each against every answerable, scored row that has no claims gold yet:
cosine with a local embedding model when one loads (`--model`, default `bge-m3`, local files
only), else the relevance gate's word coverage (`--lexical`, or when the model is not
installed: `dense_unavailable` in the summary). Rows with candidates are written to NEWSET as
`provenance.review: pending`, so they are not scored, with the proposal in `meta`:

```json
{"provenance": {"author": "owner", "review": "pending"},
 "meta": {"claims_label": {"state": "pending", "scorer": "dense:bge-m3", "proposed_at": "…",
                           "prior_provenance": {"author": "owner", "review": "accepted"},
                           "candidates": [{"id": 12, "text": "…", "subject_key": "…", "score": 0.61,
                                           "lexical": 0.5}]}}}
```

A row whose question asks about the past (the recall path's past-intent detector: "before",
"used to", "what was", "раньше", "früher", a past year) is also offered the ledger's past
values, marked `historical` with the date memory stopped holding them, and its label has
`past_intent: true`. The summary counts `past_intent` rows and `past_values`.

Every other row is copied unchanged (abstain, draft, rejected and all-of rows, rows that
already have claims gold or `claims_judged`, rows with no candidate). NEWSET is a new file
(the input is never overwritten), `private` with mode 0600 (`--privacy public` only from a
public set), and the command prints counts only. Run it on the machine that holds the
ledger: no text leaves it.

**Confirm.** `quoth eval review-claims NEWSET [--ledger LEDGER]` walks the pending rows in a
terminal like `eval review`: the question, the row's vault gold and the numbered candidates
with their scores.

| Answer | Effect |
|---|---|
| `1` or `1,3` | these claims are right: added as anchors (`{text, id, subject_key}`, plus `follow: edits` for a past value) with `claims_judged: true` |
| `n` | no candidate is right: `claims_judged: true` with no claims gold, so any claim injected there counts as wrong |
| `d` | dismiss: the row goes back unjudged |
| `s` / `q` | skip (stays pending) / quit |

Each decision restores the row's own provenance (so it is scored again), records
`meta.claims_label: {state: confirmed|dismissed, scorer, proposed, chosen, by, at}` without
the candidates' text, and rewrites NEWSET at once. With `--ledger`, a picked claim must still
be accepted and current there (or, for a past value, still a past value). Once no row is pending, NEWSET is the set to run; its claims
gold keeps resolving as the ledger changes ([Claims gold](#claims-gold)).

## The nightly gate and daily quality

`quoth refresh-nightly` scores the serving snapshot and the successor on one of two gates:
an eval suite (`--suite`, below), or the legacy gate set plus private runner
(`--gate-set`, `--private-runner`, `--quality-set`), which also scores the served snapshot
once a day. The two cannot be combined.

### The nightly suite gate

```sh
quoth refresh-nightly --pointer POINTER --vault VAULT --staging DIR --receipts DIR \
  --suite /path/to/personal/suite.json [--suite-fixture private]
```

- **Sets.** The suite's `smoke`, `regression` and `quality` sets; `tune` sets are not
  scored (listed under `suite.skipped`). The suite's `fixture` must be `--suite-fixture`
  (default `private`, what `eval convert` writes for sets of your own vault), and every set
  the suite's fixture or `any` (the built-in no-memory set), so a set written for the public
  fixture never gates a real vault. A suite that does not load or check fails the run before
  anything is built (`suite_invalid`), on unchanged-vault days too.
- **Scoring.** Each snapshot is scored with `run_suite_on_snapshot`: per set, `eval run`
  on an in-process sidecar over the snapshot (an empty in-memory ledger, so the vault store
  only; one shared BGE-M3, 2 threads; every evidence call awaited) with gold drift resolved
  against that snapshot. Snapshots, sets, manifests, tolerance files and the scoring code
  are hashed before and after (`eval_snapshot_changed`, `eval_inputs_changed`,
  `eval_code_changed`).
- **Decision.** `eval suite compare` of the serving snapshot's run (A) and the successor's
  (B), with each set's tolerances (the suite's or the entry's file, else the defaults):

| Role | Holds the switch when | Reason |
|---|---|---|
| `smoke`, `regression` | a tolerance fails, or a row loses its vault gold (`max_lost_gold`) | `suite_<id>_regressed` |
| `quality` | a paired test (vault hit@10, injected hit, abstain injections, all@10) is significantly worse, or a stale value leaks | `suite_<id>_quality_worse` |
| `tune` | never scored | – |

  Latency rules (`latency_ms.*`) are not gated: the two runs share the machine with other
  work. In `content` mode (only vault content changed, as for the legacy gate) every
  `max_drop` is at least 0.03 and a row that loses its gold is excused when this refresh
  changed or deleted one of its gold notes. A set the gate cannot compare (missing on one
  side, not `ok`) fails the run (`suite_incomparable`); more than 10 % stale rows in a set,
  or fewer than 30 left after drops, on either side, fails it as `gold_drift_excessive`.
- **Receipt.** The nightly receipt's `suite` block: `name`, `fixture`, `sha256`, `roles`,
  `skipped`, `result`, `problems`, `runs` (the run directory, relative to `--receipts`) and,
  per set, `role`, `result`, `failed_checks` (metric paths), `paired` (each test's counts,
  `p`, `significant`, `direction`), `quality_failed_on`, and the `current` and `candidate`
  headlines (scored rows, vault hit@10 and MRR, injected hit rate, abstain-nonempty rate,
  `ci95`). `lost_gold_ids` and `excused_lost_gold` are keyed by set id; `gate` is
  `quoth-nightly-suite/v1` with its `mode`. The per-set run receipts and `compare.json` stay
  in `<receipts>/suite-runs/<receipt id>/` (`current/`, `candidate/`; the newest 14 runs are
  kept), so `quoth eval suite compare` can replay a decision.
- **Quality.** The suite's quality sets are measured with the gate, on days the vault
  changed; there is no separate daily serving-quality run (`serving_quality: {status:
  not_measured, reason: suite_gate}`).

Moving from the legacy flags: convert the runner's set with `quoth eval convert --from
private-v2 real-questions-v2.jsonl real-questions.evalset.jsonl`, list it (and the former
`--gate-set` and `--quality-set` sets) in a suite, check it with `quoth eval suite validate`,
and replace the three flags with `--suite`.

### The legacy gate

Unchanged, for installs that still pass these flags. `--private-runner` is deprecated (it
executes a Python file): receipts record `deprecated: ["private_runner"]`, and a run at a
terminal prints a note on stderr; a scheduled run stays silent.

- **Sets.** `--gate-set PATH` (required with `--private-runner`) is the gate's `synthetic`
  dataset. The `--private-runner PATH` module and the `real-questions-v2.jsonl` file next to
  it form the `private` dataset (see [FRESHNESS.md](FRESHNESS.md#the-private-gate-runner)).
  `--quality-set PATH` (optional) fills the daily quality's `golden_v3` block.
- **Retrieval.** One dry-run prefetch per row on an in-process sidecar over each snapshot (an
  empty in-memory ledger, one shared BGE-M3, 2 threads, no download). A row whose evidence
  call does not finish is an error, never a miss.
- **Scores.** Per row, hit@5, hit@10, MRR@10 and recall@10 of the expected vault paths among
  the top 10 candidates. Rows without vault gold are not gated; a golden-v1 row that should
  have gold and has none fails the run (`synthetic_gold_missing`, `quality_gold_missing`).
- **Gold drift** follows renamed notes and drops rows whose gold is gone, on both sides;
  more than 10 % stale rows in a dataset, or fewer than 30 rows left after drops, fails
  the run (`gold_drift_excessive`).

Receipts: `quoth-nightly/v1` (switch decision, both gates), `quoth-serving-quality/v1`
(daily quality, legacy gate), `quoth-heartbeat/v1`. They hold aggregates and item ids only.
The legacy gate's rules are in [FRESHNESS.md](FRESHNESS.md#the-gate).

## Control lab

`control/lab.py` scores retrieval pipeline specs (`quoth.pipeline`) for the memory page's retrieval
lab, not the served prefetch path, so it does not run on `eval run`. Its ordinary-suite path
metrics come from the harness (`evals.gate.path_scores`); the temporal/abstention and
protected-facet scorers it also needs live in `control/lab_suites.py`. Its suites keep their
own formats (`eval/golden.jsonl`, `eval/q2-controls.json`, `eval/e1-temporal.json`) because
they express chronological answers and snapshot-bound excerpt facets that eval set v1 does
not. The two JSON files are synthetic placeholders (the facet suite is bound to an all-zero
snapshot digest), so a lab evaluation cannot pass on a real snapshot until they are
regenerated for it.
