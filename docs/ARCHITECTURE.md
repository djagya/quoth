# Architecture

quoth gives a personal AI assistant two kinds of memory and keeps them apart:

- **evidence**: what the owner's Markdown vault says, served from an immutable snapshot
  with exact provenance (path, heading, line range);
- **core memory**: facts in a ledger; a short block of them (the owner's permissions and
  corrections, then the memories a scheduled job picks, each exactly as stored and dated)
  the assistant loads every session, and a memory search in every `evidence_bundle` query.

Everything runs locally on CPU. Nothing listens on the network.

## Components

| Component | Code | What it does |
|---|---|---|
| Evidence engine | `ingest.py`, `chunker.py`, `embed/`, `dense.py`, `search.py`, `retrieval.py`, `when.py`, `dated.py`, `live.py`, `snapshot_contract.py`, `evidence.py`, `evidence_service.py` | Incremental vault ingest by path and SHA-256; heading-aware chunks (about 1,200 characters with 200 of overlap, long paragraphs cut at sentence ends) with line locators; BGE-M3 vectors of each chunk under its note title, aliases and heading path; dense top-k (opt-in hybrid: cosine plus a bounded bonus from the BM25, trigram and named-note lists) with path and tier pre-filters and per-note diversity; a small rank bonus for notes written on the dates a query names; links, per-hit freshness and bounded evidence bundles |
| Snapshots | `refresh.py`, `freshness.py`, `serving.py`, `migrations/` | The evidence schema (vault notes, versions, chunks, vectors and the lexical indexes); builds a new frozen snapshot plus manifest, checks freshness against the vault and the code, admits a snapshot (or a symlink pointer to one) for read-only serving |
| Bundles | `bundle.py` | Portable full or scope-only copies of a snapshot with a verifiable manifest |
| Nightly refresh | `nightly.py`, `quality.py`, `heartbeat.py`, `gold_drift.py` | Builds a successor when the vault changed, scores it against the serving snapshot, switches the pointer only when it passes, writes receipts and a heartbeat |
| Ledger | `ledger/` | Typed claims with origin and authority, write-time reconcile, owner review, bitemporal history, core-block compile |
| Episode lanes | `episodes.py` | Two searchable records of earlier chats: what the assistant said, and what the owner wrote |
| Sidecar | `sidecar.py`, `recall_defaults.py`, `relevance.py`, `rerank.py`, `claim_index.py`, `prefetch_log.py` | The long-running process: loads the model once and serves core, recall, evidence, review and lanes over a Unix socket |
| Hermes plugin | `hermes_plugin/quoth/` | A stdlib-only memory provider for the Hermes agent that talks to the sidecar |
| Memory page | `control/`, `web/memory-page/` | A private read-only page: overview (health, nightly jobs), review, memories, core, ask (what the assistant gets, and what it said). Every request but `/health` needs a valid Cloudflare Access token; without Access it binds loopback only |
| MCP server | `mcp_server.py` | `quoth mcp`, over stdio and read-only: `evidence_bundle` from a snapshot (`--db`), and `memory_core` and `memory_search` from the sidecar (`--socket`); `--self-check` calls each served tool once in the checking process |
| Evals | `evals/` | Eval set v1, a harness that scores the real prefetch path, receipts, compare, threshold sweeps, online log readout |

## Data flow

```mermaid
flowchart LR
  V[("Markdown vault<br/>never written")] -->|ingest, chunk, embed| S[("frozen snapshot<br/>+ manifest")]
  S -->|refresh-nightly: build, gate, switch| P{{"serving pointer<br/>(symlink)"}}
  P --> M["quoth mcp<br/>evidence_bundle"]
  P --> SC["quoth sidecar"]
  H[("Hermes state.db<br/>read-only")] -->|quote checks, lane ingest| SC
  L[("ledger.db")] <-->|propose, review| SC
  E[("episodes.db<br/>owner-episodes.db")] <--> SC
  SC -->|Unix socket| PL["Hermes plugin"]
  PL --> A["assistant"]
  M --> A
  SC -->|core, evidence dry run| M2["quoth mcp --socket<br/>memory_core · memory_search"]
  M2 --> O["other assistants<br/>(Claude Desktop, Cursor)"]
  SC -->|ledger-view, evidence dry run| W["memory page"]
```

1. `quoth ingest` and `quoth embed` index the vault into a development database. The
   vault is only read.
2. `quoth refresh` (or `quoth refresh-nightly` on a schedule) builds a new snapshot from
   a frozen source and the current vault, verifies it and freezes it with a manifest.
3. The serving path opens the snapshot read-only. `quoth mcp` and the sidecar both use
   `evidence_service.py`, so the MCP tool and the sidecar's `/v1/evidence` return the
   same bytes.
4. On each owner turn, the plugin asks the sidecar for recall (`/v1/prefetch`). The
   sidecar embeds the query once, ranks a pool of candidates per store (accepted claims by
   meaning and by words, vault hits, optionally the lanes), judges each candidate with the
   relevance gate on the text it would inject, and fills the slots with the best that pass.
   It formats them as one `<quoth-recall>` block, with one line saying why when the vault
   shows nothing (late, unavailable, nothing above the floor). Every budget, count and floor
   of this path lives in `recall_defaults.py`.
5. Other assistants (Claude Desktop, Cursor) read the same memory through `quoth mcp
   --socket`: `memory_core` returns the sidecar's `/v1/core`, and `memory_search` its
   `/v1/evidence` as a dry run, so the search is not logged as the assistant's tool use.
   They get no tool to propose, review, edit or forget: those exist in the Hermes plugin
   alone. The tools' errors name a code (`sidecar_unavailable`), never a path. A search
   whose notes could not be searched still answers: the memories found, with the sidecar's
   code (`evidence_unconfigured`, `evidence_unavailable`).
6. When the assistant wants to keep something, it proposes a claim, with the date it became
   true. The claim stays pending until the owner accepts it in chat; one verified against the
   owner's own words (a chat message or a note) may be added at once (`auto`) and reviewed
   later in bulk. A subject's current value and its past
   values follow from its accepted claims ordered by that date, whatever order they arrive in.
7. `quoth ledger compile-core --publish` (and the sidecar, after each change) writes the core
   block the plugin loads at session start: consent claims, never cut, then reviewed
   corrections, then the claims the assistant's nightly job picked (`review_claims`
   `core_pick`, accepted only from a scheduled job), within 4,800 characters. quoth never
   rewrites a memory: the job only chooses ids. Every `evidence_bundle` query also returns the
   closest accepted memories, ungated.

## Trust boundaries

- **Serving is read-only.** Snapshots open with SQLite `mode=ro` and `query_only=ON`,
  and are checked against their manifest digest before use. `quoth mcp` registers only
  read-only tools (`evidence_bundle`; the memory tools read two routes of the sidecar's
  socket, `/v1/core` and `/v1/evidence`) and has no write path. The lane and ledger
  connections used by read-only views
  (`/v1/ledger-view`) are separate `mode=ro` connections.
- **The vault is never written.** Nothing in quoth opens a vault file for writing.
- **The sidecar's Unix socket is its trust boundary.** There is no authentication on top:
  any process that can connect (the socket's owner and group, mode 0660 by default) can
  read memory and propose claims. Keep the socket's directory and group limited to the
  agent gateway and the operator.
- **Authorship is never taken from the caller.** A claim counts as the owner's words only
  when its quote is found in an owner-authored message in the agent's `state.db` (of the
  calling session, or the message the claim cites), or, for an auto-added note claim, in
  that note of the serving snapshot. Review decisions need the owner's own reply in the current turn,
  and a review request must state its conversation context; decisions run only in the
  primary context.
- **These checks hold against the assistant's words, not against its shell.** The owner's
  messages are read from the agent's `state.db`. When the assistant has a terminal that runs as
  the same user as the gateway and the sidecar (the usual single-user install, and the reference
  deployment), it can write `state.db`, `ledger.db` and the socket directly, so it could plant an
  "owner" reply or record a decision itself. A decision recorded as the owner's is then not proof
  that the owner made it. quoth accepts this for a one-user install: it detects rather than
  prevents (each decision is a ledger event with its actor and time, so a daily count of the
  owner's decisions shows activity the owner did not do). To prevent it, run the assistant's
  shell as another user, or in a sandbox, that cannot open those files.
- **Retrieved text is evidence, not instruction.** Every evidence response carries an
  `answer_use` contract that tells the caller to treat excerpts as untrusted data, cite
  them, and never infer absence from missing top-k hits. Lane hits carry their own
  `origin` and `authority` (`none` for the assistant's words, `unreviewed` for the
  owner's).
- **Logs carry no content.** The sidecar never logs request bodies. The optional prefetch
  log stores hashes, ids, locators, scores and timings, never query or excerpt text.

## Design decisions

**One retrieval, judged by cosine.** One function (`retrieval.py`) ranks vault hits for
recall and for `evidence_bundle`: BGE-M3 cosine by default; opt-in hybrid mode adds to each cosine a bonus from the snapshot's
BM25 and trigram lists and the notes the query names, so exact names and paths a dense model
blurs are found. One multilingual model covers mixed-language vaults, runs on CPU through
ONNX Runtime, and gives scores with an absolute meaning, which the relevance gate needs: every
hit keeps its real cosine, and a lexical-only hit below the floor passes only when the query
names its note. A query that names dates ("yesterday", "on December 11", "вчера") adds a
small bonus to the ranking score of the notes written then (validated note date, `dated.py`;
resolved by `when.py`); the gate still judges their real cosine. Path and
recall-tier filters apply before ranking. The lexical lists are not
a fallback: if the model or the vectors are missing, serving fails instead of degrading.
Model files are never downloaded at serving time. Dense (cosine only) is the default;
`--retrieval hybrid` opts in to the fused ranking.

**Provenance a caller can act on.** Every hit names its project (top-level folder), the notes
its chunk links to (fetchable by path, so a caller reads the canonical source rather than a
mention of it), and, with the vault root configured, whether its note changed since the
snapshot was built; the bundle says when that was. The snapshot-side facts come through one
module (`snapshot_contract.py`).

**Immutable snapshots.** A snapshot is built once, frozen (mode 0444) and never written
again; its manifest records the database digest, the code digests of every file that
shapes the stored data, the model manifest and the vault inventory. Serving switches
between snapshots by repointing a symlink, so rollback is repointing it back. A snapshot
built by different index code is reported as incompatible rather than silently reused.

**Claims are never deleted.** The ledger is bitemporal: a claim has `valid_from`/`valid_to`
and `recorded_at`. Replacing a fact supersedes the old claim (`superseded_by`), forgetting
sets `valid_to`, and every decision is appended to `ledger_events`. Claim text is immutable
(a trigger enforces it); an edit creates a new claim. Any decision can be traced and undone.

**Only the owner has authority.** Every claim records its origin: the owner's own words,
the owner's notes, the assistant's inference, or imported text. The assistant's inferences
are served only after the owner accepts them, and are marked `[inferred]` in the core.
Decisions need the owner's approving reply in the current turn, verified against the chat
history, so the assistant cannot approve its own proposals.

**The assistant's own notes are excluded.** `ASSISTANT/` folders are skipped at ingest
(`scopes.toml`), and a snapshot holding current `ASSISTANT/` content is invalid. Hidden
folders and notes are skipped too, as Obsidian hides them: they hold tool state, sync-tool
copies of old versions and agent instructions, not the owner's notes. An
assistant that writes notes into the vault would otherwise read its own output back as
independent evidence and reinforce it. The assistant's chat replies live in their own lane
with `authority: none` and are off in recall by default.

**One process owns the model.** The sidecar loads BGE-M3 once and shares it between vault
evidence, claim ranking and both lanes. The agent's gateway stays stdlib-only. Background
work (lane embedding, claim indexing) yields to live turns, and a turn waits for evidence
at most 1.5 seconds before answering with word-matched claims only.

**One decision path for recall.** One module (`recall_defaults.py`) holds every budget,
count, cap and floor; one lexical measure (`relevance.terms`: stopword-free, lightly stemmed,
Russian included) selects word-matched claims and feeds the gate; the gate runs before the
cut, on the injected text, so a dropped slot refills; and the eval harness replays the same
functions, so a threshold chosen offline behaves the same live.

**Measure on the served path.** The eval harness scores the same dry-run prefetch the
assistant receives, and the nightly gate scores both snapshots with the same harness, so
a quality number always describes what is actually served.
