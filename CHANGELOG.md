# Changelog

Notable changes, newest first. Versions follow `version` in `pyproject.toml`; releases are
the `v*` tags.

## 0.23.0 — a quote is the owner's only as they sent it; an index outlives code changes; more credentials masked

Index rebuild needed: no, from 0.17.0 to 0.20.5 and from 0.22.0. Yes from 0.15.0, and
`--vectors-from` keeps its vectors. Yes from 0.14.1 and earlier, with every vector computed again.

### Upgrade

- **`--allow-index-contract-rebase` and `--allow-scope-contract-change` are removed (breaking).** A job
  or script that passes one gets a usage error. Neither is needed: see below.
- **`install-release.sh` needs `QUOTH_HOME`, as an absolute path, to activate (breaking).** Without it,
  an install or `--activate` installs and switches nothing and exits 2; `--no-activate` does not need it.
  It checks `$QUOTH_HOME/staging/serving.db` before it switches: with no file there it says
  `index not checked` and goes on; a folder or manifest it cannot read stops it, and so does, on an
  upgrade, a `QUOTH_HOME` that is no folder.
- **0.22.0 and earlier refuse an index that this release built or refreshed.** To go back, point the
  serving pointer at a snapshot the older version built.
- An unfinished `snapshot` or `refresh` of an earlier release cannot be resumed by this one: finish it
  first, or start again.

### Removed

- **Breaking for a Hermes that still has its built-in memory on: the mirror of its writes.** The plugin no longer
  has `on_memory_write` and the sidecar no longer serves `/v1/mirror`, so what Hermes writes to USER.md or
  MEMORY.md no longer reaches quoth. Turn the built-in memory off, after moving what you want to keep. Claims
  copied earlier stay readable and reviewable. Update the plugin with the sidecar.
- **The models `multilingual-e5-small` and `multilingual-e5-large` (breaking).** They needed `fastembed`, which quoth
  never installed and which cannot be installed beside `tokenizers` 1.x. An index built with one has to be rebuilt with
  `bge-m3`, the default.

### Snapshots

- **An index is judged by what it stores, not by the text of quoth's code.** A manifest carries two
  numbers, `index_contract` and `embedding_contract`, instead of file digests. A test pins what a fixed
  sample vault gives, so a release that stores something else has to raise a number, and removing unused code
  no longer costs a rebuild. `quoth freshness` names the part that differs
  (`index_contract`, `embedding_contract`) where it said `code_scope_contract`.
- **A needed rebuild keeps its vectors.** `quoth snapshot --vectors-from DB` copies the vector of every
  passage whose text is unchanged from an existing snapshot of the same embedding contract and model, and
  embeds only the rest. Indexes of 0.15.0 and later have the same embedding contract.
- **A note under a built-in exclusion, or a scope `scopes.toml` no longer declares, in an index makes it
  `incompatible` (exit 4), not `invalid` (exit 5).** Both need a rebuild.
- **Changed scope rules make a snapshot stale (`scope_rules_changed`), not incompatible.** The next refresh
  labels every note again. The nightly gate is strict for that run.

### Deploy

- **`install-release.sh` stops before the switch when the new release cannot use the live index**, with the
  reason and the way out, on an install and on `--activate`. No flag skips it.
- `deploy/README.md` has an upgrade checklist, and `docs/FRESHNESS.md` says how to keep an old snapshot: the
  nightly run deletes older ones from the staging folder.

### Changed

- **A quote is the owner's only when it is in a message as they sent it.** Hermes joins neighbouring messages into one row
  at a compaction, and can write the assistant's reply as a user row. `propose_claim` and `owner_messages` now read a message
  from the first row that holds it, as approvals do, so replied-to text, a neighbour or the assistant's reply no longer
  passes as the owner's words, and a message joined to another can still be quoted. A memory cites the row its message was sent in.
  What Hermes stored joined from the start (its `/retry` does, and a Hermes from before late September 2026 joined replies without a note)
  can neither be quoted nor approve anything: say it again.
  Nor can a reply in which the end of the quoted text is not known (`"]` and an empty line come twice, or `"]` ends it), which every
  reply by voice was until Hermes changed their form in the summer of 2026.
  Nor can a `/branch` copy with an empty line in it (several paragraphs, a reply, a photo with words, a notice joined to it) once
  the first chat was deleted or sent it again with `/retry`: the copy does not say whether it holds one message or two.
  On a Hermes from before `message_uid` (late September 2026) copies are told apart by their time and words alone.
- **What Hermes writes into a chat by itself is not the owner's.** Its prompts to the assistant ("You've reached the maximum
  number of tool-calling iterations …", `[System: Your previous response …]`), a running process's heartbeat, a location
  pin and a handoff from the terminal counted as the owner's messages, because Hermes does not mark those rows; so did a
  notice that `/branch` copied without its mark. They are no longer listed, quoted or searched for: a message that begins with
  a bracket is Hermes's, whatever form it adds next (a link and `[TODO]: …` aside). Its lines about a file (`[Replied-to audio … saved at …]`,
  `[screenshot]`) and about where a message came from, the transcript of a voice note replied to, and the page or file an
  `@url:` or `@file:` brought in are cut from the owner's text. So is all that Hermes writes behind a message's pictures (what it
  recalled, its notes), and its own question for a picture without words. The words after a reply to a scheduled report (Hermes
  from November 2026) are the owner's, the report is not. A message with a line such as `[Your Name]` in it stays the owner's.
- **`episode_search` over the owner's chats follows the same rules.** Its index holds each message as it was sent, once. After
  this upgrade, and any later one that touches the rules' code, the sidecar reads the chats again in the background (some ten
  minutes for 90,000 messages) and deletes what is not the owner's; new messages are found once it has caught up.
  Should it take more than 15 minutes, `quoth health` shows both chat indexes as stale until then.
- **`undo` never reaches past something you sent.** Between your "ok" and your "undo" it passes over only what Hermes marked as
  sent by itself. A photo, a file, a command, a scheduled report or any other unmarked text stops it with `nothing_to_undo`:
  before, it could undo what an older message had decided. One "undo" undoes one message's decisions, however often it is called.
- **A message is found by its id.** `owner_messages` with a right message id under a wrong session returns the message with its
  true `locator`, and `propose_claim` stores the true one. Before, it answered `message_not_found`.
- **The assistant is told what is worth a memory.** The plugin's guide asks for what will still matter in some months, and
  leaves out what is over in days, its own tools and the text at hand; a memory adds no detail the owner did not state,
  and when they only confirm the assistant's words ("yes", "the second one") it waits for their review.
- **`owner_messages` says what a reply answers.** A Telegram reply has `replying_to`, the text Hermes quoted above it (past
  1,000 characters its two ends), so "yes, she is" can be understood. It is never evidence: a quote from it does not verify.
- **More credentials stay out.** "The password for the router is …", a JWT, a token in a link (`?token=…`), a Telegram
  bot's token, GitHub's `github_pat_…` and the value of a "client secret" are refused
  (`credential`). Chat text masks whatever is refused, a private key and any password in a link included; what stands after
  "password:" or "the password is" to the end of the line, also when the label is in bold type, in quotes (JSON), in the
  table cell in front of it or a variable's name (`DB_PASSWORD=…`), when a bracket ("Password (router): …") or a code block
  follows the label, and for "Passwort", "Kennwort" and "passphrase". After an upgrade that changes these rules, this one included, both
  chat indexes are read again in the background: what they hold from before is masked too. A text with a masked part
  whose message Hermes has deleted since leaves the index whole.
- The memory-review skill says what to do for "forget #12" when no memory has that id.
- Recall's header, the plugin's guide and the core header say the same of an `[unreviewed]` memory: your summary of
  the owner's words (the quote was checked, the wording was not).
- The prefetch log has one `tool` line for every tool call of the assistant, with its `outcome` (`ok`, a decision or
  an error code; a review call that changed nothing logs why): most failed searches and all `owner_messages` calls
  left none before. The miss rate and the join of `eval online` leave failed searches out; its call counts now include every
  tool call.
- After a restart the claim index refills 4 claims at a time (was 32), so a turn waits for less of it.
- The `memory-review` skill says how to bring a forgotten memory back (`undo` cannot): propose it again, with
  its date and subject, and accept it on the owner's next reply. The results of `review_claims` and `propose_claim`
  now carry `subject_key`, and a forget names in `restored` the memory that is current again.
- **MCP `evidence_bundle` says why it failed.** A refused call ends in its code (`not_found`, `invalid_path`,
  `invalid_path_prefix`, `invalid_evidence_request`) and a failure on the server's side in `evidence_unavailable`, with the
  cause in the server's log only. The SDK hid all of these behind "Error executing tool".
- `quoth mcp --self-check --socket` searches for a new text on every run, so the sidecar has to run its model. It was
  answered from the cache of query vectors after the first run.

### Fixed

- **Hermes plugin: every open chat ends on the current core, with fewer prompt rebuilds.** A failed prompt refresh
  followed by an undo no longer leaves a chat on the undone core. A sidecar outage no longer rebuilds every chat's
  prompt: only chats that took a turn during it and may not hold the current core are refreshed, once, when the
  sidecar answers. A core change is one refresh however many copies of the plugin or Hermes processes run. The record
  is now `$HERMES_HOME/quoth-core.json`: after the update every chat rebuilds its prompt once, and the old
  `quoth-core.sha256` can be deleted.
- A Hermes that no longer has `sessions refresh-prompts` is asked once per process, not once per chat, and the chats that wait for a
  refresh stay on record until it has the command. A damaged record is started again.
- **A gateway started before quoth's sidecar was ever run has the memory tools** (they answer `sidecar_unavailable`
  until it is up); no restart is needed. The provider no longer reports itself unavailable while the socket's
  folder is missing.
- A successful nightly refresh now removes the `nightly-*.lock` files whose database is gone and that no process
  holds; they stayed forever.
- The memory page's Overview shows the sidecar's state while an Ask is running (it said `busy`).
- A visitor whose connection breaks off leaves no traceback in the memory page's log.
- **`pip install quoth[dense]` works again.** `tokenizers` 1.0 (16 December) renamed the calls quoth uses, and the
  `dense` extra allowed it, so a fresh install without the release's hash-locked requirements could not embed or
  rerank. quoth now needs `tokenizers` 1.x. No rebuild: 0.23.3, 1.0.0 and 1.0.1 give the same token ids for both
  models (compared on 12,514 texts and 3,094 query and passage pairs). Two tests read with the real library.
- **A second backfill over the same pages stores no copy of a value that was replaced since**, in whatever order the
  pages come: a dated proposal repeats a past value when memory shows that value for that day (a page that repeated a card
  which a newer one then ended is stored once). The day it ended, a value
  you corrected or reworded, and a note without a date are answered as before
  ([docs/LEDGER.md](docs/LEDGER.md#the-same-fact-again)). Nor do its waiting pages end each other run after run: one that
  lost to a newer one is news again once you have decided on that one.
- **Forgetting an edited memory forgets what it linked.** The wording it had before the edit no longer ties two subjects
  together, so another subject's memory no longer shows among the past values.

## 0.22.0 — an "ok" approves what was shown; dates are computed; five-view memory page; read-only MCP memory tools

0.21.0 was not published. This release has everything under 0.21.0 below too; where the two differ, 0.22.0 holds.

### Upgrade

- **It refuses an index built by 0.20.5 or earlier** (`quoth freshness`: `incompatible`, `code_scope_contract`), so
  build a full one with this release's `quoth snapshot` before you activate it; the first refresh fails otherwise.
- **Back up `ledger.db` first: from 0.20.5 it passes two one-way migrations, 0006 (see 0.21.0) and 0007.** 0007
  clears the ends and successors stored on accepted memories, which are now read from the memory's subject. The
  current memories stay the same; a past value may show another end than before (a value corrected to an earlier
  one now ends the day it began).
- **Stop the sidecar before `install-release.sh --activate`**, and run no `quoth ledger` command until the new one is
  up: the first one upgrades `ledger.db`, and an old sidecar still running on it then serves past values as current
  and fails each time it would replace or end a memory. Restart `quoth-control` too: it reads the same file.
- **Move permissions out of memory first.** Accepted `consent` memories leave the core when the new sidecar starts.
  Look for them in the core (`/quoth core`) and among the pending ones, and record those the assistant relies on
  in its skills.
- **Update the plugin and its skills with the sidecar.** `propose_claim` has no `agreement_quote` (an agreed
  recommendation is an ordinary proposal that waits for review), and `review_claims` no `undo_auto`, nor `quoth
  ledger` an `undo-auto` (`reject` drops an auto-added memory, `undo` takes a review back). Old events with these
  names stay in the history.
- **`quoth ledger` has no `--via`**, and a dropped memory no longer drops a copy that is back in review. Copies a
  release before 0.18.1 returned to review, and that still wait there, are dropped one by one.
- **`refresh-nightly` takes only `--suite` (breaking).** The legacy gate is removed: `--gate-set`,
  `--private-runner` and `--quality-set` are now usage errors and `--suite` is required, so a scheduled job that
  still passes them fails until it is changed. Instead: convert the runner's set with `quoth eval convert --from
  private-v2 real-questions-v2.jsonl real-questions.evalset.jsonl` and list it in a suite, next to the former
  `--gate-set` and `--quality-set` files (they are eval sets already; each set's `fixture` must be the suite's).
  Check the suite with `quoth eval suite validate` and pass `--suite`
  ([docs/EVAL.md](docs/EVAL.md#the-nightly-suite-gate)). A job that already passes `--suite` changes nothing. The
  daily serving-quality measurement went with the legacy gate (receipts keep `serving_quality: not_measured`).
- **Snapshot bundles are removed (breaking).** `quoth bundle export|validate|import` and `docs/BUNDLES.md` are
  gone. To copy a snapshot, copy its frozen `.db` and `.manifest.json` together and open the copy with `--db`; to
  serve one through a pointer, build it in place with `quoth snapshot`. There is no one-scope export: to keep notes
  out of a snapshot, list them in the vault's `.quothignore` and build one with `quoth snapshot`.

### Memory

- **A reply approves only what the owner had seen.** A chat decision on a memory, or on a suggestion, recorded
  after the approving message is refused whole (`recorded_after_approval`); an old "ok" that a Hermes compaction
  puts back as the newest message approves nothing. A second's rounding of Telegram's times is allowed for.
- **A live "ok" survives every compaction of its turn.** The owner's message is read as it was first stored, never from a
  row a compaction wrote (told by Hermes's `message_uid`), so Hermes's todo list, a restated task or an unanswered message
  joined to it change nothing. **This needs a Hermes with `message_uid` (added in late September 2026)**: on an older one no
  chat approval works.
- **A forget takes only a memory the message names.** "forget #12", "#12: forget" and "забудь #12" forget memory 12 and no
  other, whatever the words beside the number. A message without a `#` number works as before.
- **An edit is the owner's own text.** `edit` needs their "3: text" or "#12: text" and takes that text only; a
  bare "ok" or a quoted sentence no longer edits. The whole reply may be quoted, however long the new text is.
- **More plain replies work.** "3: не курю" and "3: no sugar in coffee" are new texts, "да, всё верно" and "yes, all
  correct" are assents, "да, но удали 2" drops 2, "отмени пожалуйста" undoes. "ok, but 3: …" approves the round and
  edits 3; other words before an edit ("update 3: …", "ok, except 3: …") approve the edit alone. A bare "no" or "3: no"
  still approves nothing, and refuses the whole reply. Whether "3: not relevant" is a fact or a remark is the
  assistant's to judge: the review skill has it leave the item and ask.
- **An auto-add never replaces a value the owner reviewed**: it waits (`reviewed_value`). One dated before that
  value is still added as its history.
- **Credentials stay out.** A proposal, rewrite or edit whose text or quote holds a password, key, IBAN or card number is
  refused (`credential`), and `quoth ledger seed` leaves such rows out (`refused_credential`). Ordinary words after a
  label ("a password manager"), phone numbers and dates are not credentials. A long run of numbers is checked quickly.
- **One source for when a memory held.** The core, recall, the review card, the past values and the memory page read
  it from the same place, so a value never shows an end inside the value that corrected it. The review card's date
  range does too.
- **Days are the server's days.** A message sent at 00:30 shows its own day, not the day before in UTC. An undated
  note reads "noted on D", no longer "said on D".
- **A core file cut short blocks nothing.** Each core file is replaced whole, and a `quoth ledger` decision publishes
  the core beside the ledger again. Set `TZ` for the whole service, not in the sidecar's run script alone.
- **The core follows every decision.** The sidecar and `quoth ledger` publish it whenever it differs from the ledger,
  so a failed publish is retried at the next decision, and `core` is in a reply only when the core changed. An undo
  reply no longer has `core_stale`.
- **A picked memory that ends gives its place to the reviewed one its subject has now**, whatever ended it. A reviewed
  value now enters the core at once, instead of after the next nightly pick, when it replaces an unreviewed value that
  had replaced the pick, or is current again because the pick's "ok" was undone.
- **A short quote no longer blocks another.** One quote inside another counts as the same (`same_quote`) only from
  4 words on; equal quotes still do.
- **Permissions stay out of the core.** An accepted `consent` memory is no longer in every core and the nightly
  pick refuses it (`not_core_kind`): the plugin and the memory-review skill now send what the assistant may or
  may not do to its skills. A `consent` memory still needs the owner's review and is still found by search.

## 0.21.0 (not published; part of 0.22.0)

### Upgrade

- **Ledger migration 0006 is one way.** It drops the use counts (`use_count`, `last_used_at`) and `scope`; no
  earlier release opens the ledger again. Back up `ledger.db` first (`sqlite3 ledger.db ".backup
  ledger-<date>.db"`, or a file copy while quoth is stopped).

### Memory

- **The core orders consent first**, then by kind and id; nothing counts uses any more. Consent and boundary
  memories are never added without the owner's review, and the nightly pick refuses them (they are in every core).
- **Overlapping quotes wait for review.** A proposal whose quote overlaps a live claim's quote (`same_quote`) is
  stored pending, never auto-added.
- **One message, however many rows Hermes keeps.** A message is its timestamp and the owner's words: the copies a
  compaction kept or carried (a row Hermes hid included) share history, `cited_by`, an approval's cap and
  `undo`, and `owner_messages` lists the message once. A compaction carrier now yields the turn
  it holds; a carrier with two end markers yields nothing. Hermes's own todo list is never the owner's words.
- **A memory with no stated day says when it was noted.** The core and recall read "said on D" for the owner's
  words and "noted on D" for the assistant's inferences and imports; a stated day still reads "since D".

### Memory page

- **Five views.** Overview (with the sidecar's health and the nightly pick and refresh jobs), Review, Memories, Core
  and Ask. The retrieval lab, Recall and Refresh history are gone, with `control/lab.py`, `lab_suites.py`,
  `observations.py`, `parity.py`, `quoth.pipeline`, their routes (`--snapshot`, `--model-cache`, `--receipts`,
  `--lab-state` flags too) and the two lab eval placeholders.
- **A memory's page** shows what it says (marked as the assistant's summary unless you reviewed it), your own
  quote, where it came from, and `forget #N` / `#N: new text` ready to copy. With the sidecar's
  `--prefetch-log` it also says when the assistant last looked it up, within the days the log keeps.
  Memories open on what was added this week, with a not-reviewed count and filter; core lines link to
  their memories.
- **Ask** shows what the assistant gets for a question (one `/v1/evidence` dry run, not logged as its own search)
  and what it said before, with note excerpts as long as the assistant's. `POST /memory/recall` is
  replaced by `POST /memory/ask`.
- The page shows its own version even when the sidecar is down or busy.
- A blank request line now gets the 400 page with the strict headers, like every other malformed line.

### Hermes plugin

- **A changed core reaches open chats.** The plugin fetches the core at every prompt build, and after a core
  change it runs Hermes's `sessions refresh-prompts`, so an open chat rebuilds its prompt once. The memory tools are
  there whenever quoth is configured, also when the sidecar starts after the gateway.
- **`evidence_bundle` fills with word matches only through a rare word.** `/quoth recall` is an evidence dry run.
- **Health:** a core FAIL row, a backlog WARN and a plugin/sidecar version check.

### MCP

- **`quoth mcp` serves two read-only memory tools.** With `--socket PATH` (bare:
  `$QUOTH_HOME/quoth.sock`, where `quoth sidecar` listens) the server adds `memory_core` (the
  owner's current core block, what their own assistant's session starts with) and
  `memory_search` (what that assistant's `evidence_bundle` returns for a question: up to 6
  accepted memories and the note excerpts). Both read the sidecar's existing `/v1/core` and
  `/v1/evidence`, the search as a dry run, so it is not logged as the assistant's tool use.
  No tool can propose, review, edit or forget, and an error names a code (`sidecar_unavailable`),
  never a path. Calls reach the sidecar in parallel, as a client sends them. When the sidecar
  cannot search the notes, `memory_search` still answers with the memories it found and the
  sidecar's code (`evidence_unconfigured`, `evidence_unavailable`), as the assistant's own
  tool does. `--db` alone still serves `evidence_bundle` only; `--vault` and `--retrieval`
  need `--db`. How to connect Claude Desktop and Cursor is in `docs/MCP.md`; ChatGPT needs a
  remote server with sign-in, which is not built.
- **`quoth mcp --self-check`** calls each served tool once in the checking process (no MCP
  client, no child process) and exits 0 with `OK quoth mcp: <tools>` or 1 with
  `FAIL quoth mcp: <tool> (<code>)`. A snapshot that answers with no excerpt fails it
  (`no_evidence`), as it fails the nightly. Through `--socket` it loads no model, so a
  scheduled job runs that form hourly; the `--db` form loads BGE-M3 again, in its own
  process. The nightly refresh uses it after a switch, on the copy of the model its gate
  already loaded, instead of starting a `quoth mcp` child that loaded the model a second
  time.

### Removed

- **Breaking (CLI): `quoth ledger expire`** and **`quoth eval online --since/--until/--max-turns`** with the late-tail
  report.
- The nightly's stdio probe (`stdio_probe`, `probe_env`, `probe_payload`, `tool_error_class`):
  `nightly.py` no longer imports `mcp.client`, and the receipt's `self_check` says
  `in_process` where it said `stdio`.
- `nightly.ProbeError`: a failed self-check is the self-check's own `CheckFailed`. The
  receipt does not change (`self_check_error: {code, class}`), and the check keeps the
  stdio probe's bound of 180 seconds.

## 0.20.5 — the memory panel becomes its own page behind Cloudflare Access

### Memory page

- **The memory panel is a standalone page.** `python -m quoth.control` serves it at `/` (`index.html`, `boot.js`,
  `control.css` from `web/memory-page/`, packaged as `quoth/_memory_page`) with its API under `/api/memory/v1`.
  Every view stays as it was: overview and health, review queue, memories, core with the nightly picks, recall,
  what the assistant said, refresh history, and the retrieval lab with a frozen snapshot. Light or dark follows
  the operating system; phones get the tab strip and card tables.
- **Cloudflare Access at the origin.** With `--access-team-domain <team>.cloudflareaccess.com` and
  `--access-aud <tag>`, every request except `GET /health` needs a valid `Cf-Access-Jwt-Assertion` (RS256, a
  current team key, your audience and issuer, inside its validity window): no header 401, a bad token 403, keys
  that cannot be fetched 503. Without the flags the page binds loopback only; a non-loopback `--host` without
  them refuses to start.
- **Strict headers on every response**: a self-only Content-Security-Policy, no framing, no referrer, no-store.
- **Sign-in checks hold up under load.** Requests that arrive while the team keys are being fetched (the hourly
  refresh, or a rotated key) wait for that fetch instead of failing with 503 or 403; the fetch has one 5-second
  deadline in total (DNS, connect and a slow body), after which the request gets 503 and its thread is free. A
  token past `exp` is refused with no grace (30 seconds of clock skew stay allowed on `iat` and `nbf`). A
  client silent for 30 seconds is disconnected. The server's own error pages (400, 414, 431, 505) carry the
  strict headers too. Without the Access flags `--host` accepts only `127.0.0.1` or `localhost`.

### Removed

- **The Hermes WebUI extension.** `web/control-surface/extensions.json`, the `hermesExt` registration and
  launcher, the WebUI token file (`--token-file`) and `quoth hermes-plugin path --webui-extension` are gone. The
  Compose template runs the page on the Compose network for a Cloudflare tunnel, with the Access flags from
  `QUOTH_ACCESS_TEAM_DOMAIN` and `QUOTH_ACCESS_AUD`, and no WebUI mounts.

## 0.20.4 — the core fills itself from a nightly pick; evidence_bundle searches memory; use counting removed

### Memory

- **Instructions for the assistant are not memory claims.** The plugin guide tells the assistant that an
  instruction for how it should do its work (add bookings to the calendar, attach the tickets, reply in a given
  format) belongs in its skills, not in `propose_claim`. Permissions and boundaries stay consent claims, which
  always wait for the owner's review.
- **The core fills itself from a nightly pick.** A scheduled job reads the memories that may fill the core
  (`review_claims action=core_input`, pages with a total, the room left and a stamp of the newest change) and
  picks ids best first (`action=core_pick`, up to 200 ids, with the stamp the first page returned). quoth accepts a pick only from a scheduled-job
  context (Hermes cron), refuses bad ids one by one and stores the rest (a `core_picked` ledger event; no
  migration). The core is now the consent claims (never cut), reviewed corrections, then the picked claims, each
  exactly as stored with its date (`(since YYYY-MM-DD)`) and `[unreviewed]` when the owner has not reviewed it;
  a claim that stops being current leaves at the next compile. Before the first pick it is the reviewed-only
  core; what changed there: consent first, each line dated, and 4,800 characters instead of 3,200 (a budget of
  6,000 at 0.2 headroom). A picked claim that the owner edits, or that a value the owner reviewed replaces, stays picked as that
  successor; an unreviewed replacement waits for the next pick. The pick stores the stamp it read, so a memory
  added while the job runs is offered the next night.
- **`/v1/health` reports the pick** (`core_picks`): red with `core_picks_behind` when a change to accepted
  memory made after what the pick had read has waited more than two days for a new pick. The core check
  (`core`) is red when the published core's sha256 differs from the compiled core's: an unpublished pick, a
  budget change or a changed date now show, and the sidecar republishes at startup.
- **Every `evidence_bundle` query searches memory.** The reply carries `memories`: up to 6 accepted current
  claims closest to the query, picked as prefetch picks claims but with no relevance gate; `memory_history`
  reads the same list, so it no longer depends on the per-turn push's floors. The tool log records their ids.
  `--claims-min-cosine 2 --claims-min-lexical 2` now turns the per-turn push of memories off without touching
  memory search.
- **Use counting is gone.** Injected claims are no longer counted (`use_count` stays in the schema, unused), the
  core no longer reorders by use, and the WebUI drops its "Used in recall" line.

## 0.20.3 — owner_messages lists each message once and stops sorting message text

No ledger migration and no index-contract file changed. Restart the sidecar.

### Memory

- **`owner_messages` is fast and lists each message once.** A page no longer sorts message text (9-10 s a page on
  the owner's state.db): it finds the range sessions-first through the `(session_id, timestamp)` index and reads
  text only for the rows a page walks. Rows with one timestamp and one content (copies a compaction kept) are one
  message, listed by its lowest id; a claim citing any copy shows in that message's `cited_by`, and in the
  `{locator}` read. `offset` is still a position in the range's rows and `next_offset` still passes back. Fields
  are unchanged.

## 0.20.2 — owner_messages lists the memories already taken from each message and reads one whole

No ledger migration and no index-contract file changed. Reinstall the plugin and reload the gateway;
restart the sidecar.

### Memory

- **`owner_messages` lists what was already taken from each message.** Every message, listed or read
  by locator, has `cited_by`: the claims taken from it that still stand (pending, or accepted current or past), each
  `{id, text, kind, review_status}`, from one ledger query per page. The nightly job skips what
  Sera already proposed from a message instead of storing the fact twice.
- **`owner_messages` reads one message whole.** With `{locator}` the tool and
  `POST /v1/owner-messages` return that owner's message uncut (`truncated: false`), redacted as the
  list is; `message_not_found` when it is not one. A voice-note transcript over the list's 4,000
  characters is read in full this way. An empty `locator` is no locator.

## 0.20.1 — an earlier restatement by the owner dates a memory's shown since

No ledger migration and no index-contract file changed: the ledger and the serving snapshot
carry over from 0.20.0. Reinstall the plugin and reload the gateway; restart the sidecar.

### Memory

- **An earlier restatement is shown, never moved.** The owner's verified words repeating a memory
  with an earlier date (a backfilled morning page) record one `restated` event with that date and
  source; the propose reply carries `restated`. Nothing is copied and no stored date, review status
  or current value changes. Recall, the review card, the unreviewed digest, past values and the
  control panel show the value since the earliest restated date that no other value of its subject
  reaches (`ledger.spans`, read each time). A restatement counts as a re-proposal in health and
  the proposal audit.

## 0.20.0 — dated memories, auto-add from the owner's words, a Telegram review card; hybrid retrieval reweighted (still opt-in)

The ledger upgrade is one-way: back up `ledger.db` before the first start (0.19 does not read
the upgraded ledger). Reinstall the plugin and reload the gateway; restart the sidecar.

### Memory

- **Memories are dated.** `propose` takes `valid_from`, when the fact became true (default: the
  cited message's time or the cited note's date). Recall shows "(since …)" and past values as
  "previously (from … until …)". A value dated earlier that arrives later is kept as history;
  a correction that names the claim it replaces (`supersedes`) ends it whatever the dates.
- **Auto-add.** With `auto=true`, a memory backed by the owner's verified words (a chat message
  or a note in the serving snapshot) is added at once, unreviewed: recall serves it, the core
  takes it only after the owner's review. It waits for review instead (`auto_refused`) for
  consent, words or a source with a history, a second value of one subject from one source, a
  value at the same instant as the current one (or a date-only one of that day), a correction
  dated before what it names, and private notes.
- **Bulk review** lists unreviewed memories in batches with the existing grammar.
- **`owner_messages`** (plugin tool) lists the owner's own messages for a date range with
  verifiable locators, credentials redacted.
- **Upgrade.** Ledger migration 0005 adds the stored order of same-instant values; on first
  open, claims 0.19 dated by their acceptance are dated by when they were said and each
  subject is settled once. `/v1/health` reports `unreviewed`. The CLI `propose` dates an owner
  statement by the message it cites.

### Plugin

- **Review card on Telegram.** `/quoth review` posts one message that walks through the
  memories quoth added without review, oldest first: a header with the count left, kept and
  dropped, and a breakdown by kind, source and date, then the memory with the quoted words that
  back it. Keep, Drop, Skip and Undo edit the same message in place; each tap goes through the
  usual review path with a recorded approval that names it. Only the Telegram user who opened
  the card, on that card, can act, and consent memories still need the text review. It needs a
  Hermes with `register_telegram_handler`; without it the plugin loads and the text review
  works as before. Reinstall the plugin, reload the gateway. Restart the sidecar.

### Serving

- **`quoth mcp` ranks dense by default**, like the sidecar (`recall_defaults.RETRIEVAL`). It
  defaulted to hybrid (equal-weight RRF) before, against its own docs; pass `--retrieval hybrid`
  for the reweighted hybrid below, and restart the MCP server after upgrading.
- **Hybrid retrieval ranks by cosine plus bonuses** (`--retrieval hybrid`, `retrieval.fuse`)
  instead of equal-weight reciprocal-rank fusion. A hit scores its BGE-M3 cosine (with the
  0.19.3 date bonus) plus 0.03 for a top BM25 or trigram match and 0.3 for a note the query
  names, each falling to half at rank 10 (`HYBRID_BONUS`, `HYBRID_FALLOFF`). Word matches now
  reorder near-ties instead of outvoting the dense list.
- **Hybrid stays opt-in; dense stays the default.** Hybrid finds more answers in the top 10,
  injects a few more of them and finds notes the query names by title far more often, but on
  the maintainer's small set of real questions its MRR is a few points below dense's, past
  the nightly 0.02 tolerance. That set is too small to separate the gap from noise, so the
  default is decided again once more real questions are labelled.
- **A plain word never names a note.** A title, alias or path names a note as a phrase of
  two or more words ("voice guide", "rtx 5090") or as one token mixing letters and digits
  ("RTX5090", "H100", "qwen3"). A plain word or a bare number ("garden", a year) named the
  wrong note on every golden-set question that had one.

## 0.19.3 — date phrases in a question, clean sidecar shutdown

The plugin changed: reinstall it and reload the gateway. Restart the sidecar. No index-contract
file and no ledger migration changed: deployed snapshots keep serving.

### Recall

- **A date in a question nudges that day's notes up.** "yesterday", "today", "this week",
  "last week", "this month", "last month", ISO dates, `11.12`, `11.12.2026`, "December 11",
  "the day before December 11" and the Russian forms ("вчера", "на этой неделе", "11 декабря")
  resolve to a date range against the sidecar's clock and timezone (set `TZ`). Chunks of notes
  whose validated note date falls in that range get one bounded score bonus
  (`recall_defaults.DATE_BONUS`, 0.12). The gate still judges each hit's real cosine and a
  date never names a note, so a date can change which passing hits come first, never what
  passes. A question without a date phrase ranks exactly as before. Two dates or a span of
  days name no date; some numbers that look like dates ("Ubuntu 22.04") are read as dates and
  only nudge.
- **Evals resolve dates against each row's `asked_at`:** `eval run`, the nightly gate and the
  daily quality scorer pass it as `now` (dry runs only), so dated rows score the same whatever
  day the job runs. The nightly code fingerprint now covers `retrieval.py` and `when.py`.

### Sidecar

- **SIGTERM shuts the sidecar down cleanly** (closes the socket and stops background work),
  so an s6 restart no longer waits for the kill timeout.
- **Episode WAL files are capped** (`journal_size_limit` 64 MiB), and background embedding
  stops between batches once the sidecar is stopping.

### Plugin

- **The guide asks Sera to propose in the same turn** when the owner states a durable fact,
  preference or decision, with their exact words as `quote`; inferred facts are still proposed
  as inferences. The `evidence_bundle` description says a date in the query ranks notes
  written then a little higher.

## 0.19.2 — `evidence_bundle` says it searches by meaning

The plugin changed: reinstall it and reload the gateway. No code, index or ledger change.
Locked `filelock` 4.5.1 and `opentelemetry-api` 1.46.1 (known vulnerabilities in 4.2.4 and 1.45.1).

### Plugin

- **The `evidence_bundle` description no longer promises exact-word matching.** Vault
  retrieval is dense (cosine) by default, so a query mixing languages or naming a model can
  miss a note that holds those words. The description now says hits are ranked by meaning
  (also by words under hybrid retrieval), that a note missing from the hits is not proof it
  is absent, and that an exact word, name or model number needs a case-insensitive word
  search of the files or a look at the folder that would hold it.

## 0.19.1 — a second look at presort accepts

Only the `memory-review` skill changed (3.8.0): reinstall the plugin. No code, index or ledger change.

### Review

- **Presort takes a second look at every `accept`** (`memory-review` skill 3.8.0). After the
  first pass the assistant pages its `accept` suggestions and asks three questions of each
  wording (about the owner? true in a few months? worth saying in every conversation?); any
  "no" or "maybe" becomes `covered`, `stale` or `reject`. On the box the 3.7.0 rules alone
  moved 7 of 47 seed-import accepts; a second look moved 24 more.

## 0.19.0 — "what was it before", the short rule under rerank, judged sweep precision

No index-contract file and no ledger migration changed since 0.18.2: 0.17 snapshots keep serving.
The plugin changed (`memory-caller` skill 2.1.0): reinstall it and reload the gateway.

### Recall

- **The short-message rule also holds when a rerank rule decides.** `Gate.vault`'s rerank
  branch returned before the short-query check, so with any `--vault-min-rerank` /
  `--vault-max-rerank-gap` a one-word message ("thanks") injected whatever the reranker
  passed. The rule (at most `vault_short_terms` content words: a shared word or
  `vault_short_min_cosine` needed) now applies on both paths; a message that names the note
  still passes. Serving without rerank rules is unchanged.
- **"What was it before": past values in recall.** When a turn asks about the past, prefetch
  now also serves the values its claims replaced, each under its current claim, newest first,
  as an indented `previously (from … until …; replaced by #N, not current)` line. Only an
  accepted value that a newer fact superseded counts: an owner's edit is a rewording of the
  same value, and forgotten, rejected, expired and pending claims never come back. Past values
  share their claim's gate verdict and the claims cap (6, at most 3 per claim). Past intent
  is a small lexical detector in English, Russian and German ("before", "used to",
  "previously", "earlier", "back then", "what was", "раньше", "до этого", "früher",
  "damals", a past year or date; weak words need a past-tense verb, so "Before I go, …" is
  not one). The past path is one recursive SQL query; other turns run nothing extra.
- `/v1/prefetch` takes `include_history` (true forces the past path, false turns it off) and
  reports `history: {asked, items}`; `evidence_bundle` takes `include_history` and then adds
  `memory_history` (matching memories with the values they replaced), so the assistant can ask
  for history when recall did not show it. Without the flag the tool's reply is unchanged.
- The plugin guide, the `memory-caller` skill (2.1.0), `/quoth recall` and the WebUI recall
  view show past values as past, never as current facts.

### Evals

- **The sweep no longer rewards injecting no claims on sets without claims gold.** Block
  `injected_precision` counts every injected claim or episode that is not gold as wrong, so on
  a set with no claims gold a claims gate that drops all claims looked like a precision gain.
  New `judged_precision` counts only items whose rightness is known (vault items, claims on
  `claims_judged` rows, any matched item); the sweep's objective uses it, so such a gate ties
  and the gentler config wins. `injected_precision` is unchanged in receipts.
- **`follow` on claim anchors.** `current` (default, as before), `edits` (rewordings only:
  the value as it was; a superseded value resolves as `historical`, reported in
  `claims_gold.historical`) or `none` (that exact claim; an old wording is `edited`). A past
  value injected under its claim matches such gold like any claim. `stores.claims.history_rate`
  counts rows where a past value was injected; `eval sweep` replays past values with their claim.
- `eval label-claims` also offers past values (marked, `follow: edits` once picked) to rows
  whose question asks about the past.
- The public claims set gains three "what was it before" rows and one past-intent false
  positive (10 rows).

## 0.18.2 — clear dropped copies, a stale-core health check, stricter presort, claims gold

No index-contract file and no ledger migration changed since 0.18.1: 0.17 snapshots keep serving.

### Evals

- **Claims gold that survives a changing ledger.** A row can name an expected claim by an
  anchor, `{"store": "claims", "match": {"claim": {"text", "id"?, "subject_key"?}}}`. `eval
  run` resolves it against the target ledger at the start of a run: by id when its text still
  matches, else by text, else by `subject_key`, then forward through edits and supersedes to
  the claim that is accepted and current now. Unresolved gold (`not_found`, `ambiguous`,
  `pending`, `rejected`, `expired`, `forgotten`, `no_ledger`) is reported in the receipt's
  new `claims_gold` section and taken out of the row, never counted as a miss: a row left
  with nothing to score is skipped. A `--socket` run resolves against `--ledger`, read-only.
- **Judged claims precision.** `expect.claims_judged: true` says a row's claims sources are
  every claim that answers it (possibly none). `stores.claims.judged_n`, `judged_precision`
  and `judged_items_mean` then say how many injected claims were right; `eval sweep` reports
  `claims_judged_precision` and suite headlines carry the claims numbers when a set has them.
- **`quoth eval label-claims SET --ledger DB --out NEWSET`** proposes claims gold for a set's
  answerable rows from the ledger's accepted claims (dense with a local model, else word
  overlap) as `review: pending` rows, which are not scored. **`quoth eval review-claims
  NEWSET`** lets the owner pick the right claims, say none is right, or dismiss, row by row.
  Nothing is confirmed without the owner; NEWSET is private and the commands print counts only.
- `provenance.review` gains `pending`; the v2 JSON schema has the anchor and `claims_judged`.
- The public fixture gains `eval/public/claims.jsonl` (6 synthetic claims-gold rows, run by
  the `public` suite as `claims`), so CI covers resolution and judged precision.

### Diagnostics

- **Proposal audit.** `deploy/diagnostics/quoth-proposal-audit.py` (stdlib, read-only,
  counts only) reports where rejected proposals come from: outcomes by origin, proposer, kind,
  presort suggestion, mirror action, text length and shape, plus presort precision, time to
  decision, re-proposals after a rejection and repeated rejected texts. Not in the wheel.

### Review

- **Stricter presort (memory-review skill 3.7.0).** A ledger audit showed the owner kept almost
  none of what presort marked `accept` without rewording it, and none of the setup/environment
  or project-status notes or the `keep` items. Presort now suggests `accept` only for durable
  facts about the owner (identity, people, preferences, consent, corrections), always with the
  final wording in `text`; setup notes, project status and the assistant's own notes go to
  `covered`, `stale` or `reject`; `keep` is retired (unsure → `reject` with a note). An
  operator-requested re-presort re-suggests every pending claim.
- **Copies of memories you already dropped clear in one step.** Releases before 0.18.1
  restored an original's confirmed copies to pending when the owner dropped the original.
  Those copies now form a junk bucket, `dropped_copies`: pending, latest decision `restored`
  with `target_dropped` = X, X's latest decision the owner's `rejected`, nothing decided
  since. Copies restored by expiry by age or latest-wins are not in it. Applying the bucket
  (`apply bucket=dropped_copies bucket_stamp=…`, or a page by `ids`) rejects each as a
  duplicate of its original under the approval's batch, so `undo` returns them. No presort
  suggestion is needed; the other junk buckets leave these copies out. The digest and ledger
  health show the count (`dropped_copies`).
- The memory-review skill (3.6.0) offers them first in the bulk clean-up: "N copies of
  memories you already dropped. Clear these? (ok / skip / show)".

### Health

- **The sidecar keeps the published core current outside reviews too.** At startup it publishes
  the core when the published one is missing or stale (`core_freshness`), and an auto-accepted
  proposal republishes it like a review does (`core` in the propose reply). `/v1/core` serves
  the published file once one exists, so a core left behind by an operator's CLI accept or an
  older release is no longer served until the next review.
- **A stale core turns health red.** With a core directory (`/v1/health` with `--core-dir`,
  `quoth ledger health --core-dir DIR`), health compiles the core in memory and compares its
  claim ids with the published `core.json`: `core: {status, published_sha, missing, extra,
  compiled_at}`, counts only. Red with `core_stale` when they differ, `core_unpublished` when
  nothing is published while accepted core claims exist, `core_unreadable` for a broken
  manifest. A reordering by use counts is not staleness.

## 0.18.1 — a dropped memory takes its copies; the sidecar republishes the core

No index-contract file changed since 0.18.0: 0.17 snapshots keep serving.

### Review

- **Dropping a memory drops its confirmed duplicates.** An owner's reject (`reject`, or
  `apply` of a junk suggestion) no longer brings back the copies the owner had earlier
  confirmed as its duplicates. The whole family goes in the same transaction and under the
  same approval: copies already rejected stay rejected, and copies that are pending only
  because the system restored them are rejected again (`family_of`), so `undo` returns them
  with the original. The family is transitive (copies of copies). Pending `duplicate`
  suggestions, copies the owner decided again, and accepted claims are never touched. Reject
  results carry `family: {root, ids, rejected_now, already_rejected}` in place of
  `restored_duplicates`, and the re-rejects count toward the 200-decision approval cap.
  Expiry by age and latest-wins still restore copies: the owner never decided those.
- The memory-review skill (3.4.0) reports a drop as "Dropped #X and its N confirmed copies."
- **The sidecar republishes the core after a review.** The assistant's gateway has no `quoth`
  command, so the core it was told to publish could go stale after accepts. With `--core-dir`,
  each review decision that changes accepted memory (accept, edit, forget, undo_auto, an
  apply that accepts, an undo that reverts accepts) now publishes the core under the
  sidecar's lock at the budget it serves, and the reply carries `core: {published, claims}`.
  A failed publish is reported as `core: {error, reason}` and never fails the decision.
  Health shows the last attempt (`core_publish`). The memory-review skill (3.5.0) tells the
  owner the core was updated and runs `compile-core --publish` only on a core error.

### Evals

- `eval sweep` judges configs against the live gate, not against no gate. The reference is
  the receipt's recorded gate (`config.gate`), else the serving default. A config is
  eligible only when it loses no answerable row the reference injects (`--max-lost-hits`,
  default 0), keeps the injected hit rates within `--max-loss`, and does not raise
  abstain_nonempty_rate by more than `--max-loss`. It is recommended only when it beats the
  reference on the objective; otherwise the sweep says to keep the live gate. A sweep
  against no gate could recommend a config worse than the gate already running.
  `--reference none` keeps the old comparison.
- `eval sweep R1 R2 …` (or `NAME=PATH`) sweeps several receipts at once: a config must be
  eligible on each, configs rank on the pooled rows, and the output gives each receipt's
  reference and recommended metrics. A pick tuned on one golden set can lose answers on
  another or raise false injection on the no-memory set.
- Rerank and claims configs keep the reference's short-query rule, and claims configs its
  vault floor and gap. Before, rerank configs dropped the short-query rule and a claims
  pick turned the vault gate off.
- The sweep's JSON is now `quoth-eval-sweep/v2`. `lost_hits` and `loss` are measured
  against the reference. New fields: `reference`, `reference_gate`, `max_lost_hits`,
  `rows`, `gained_hits`, `abstain_rise`, and `sets` (per receipt; with several receipts
  each config also carries its per-receipt verdict). `baseline` is still the no-gate row.
  `receipt` is only present for a single receipt.

## 0.18.0 — eval set v2 and suites, a public benchmark, quieter short messages

No index change: 0.17 snapshots keep serving, no rebuild. Install the release and restart
the sidecar. The short-message gate rule is on by default; miss capture and the suite gate
are opt-in (`--capture-misses`, `refresh-nightly --suite`), and the nightly's old gate flags
keep working.

### Recall

- **Short messages need a shared word or a close match.** A query of at most 1 content word
  ("thanks", "good night", "ты бот?") injects a vault hit only when the hit holds that word or
  reaches cosine 0.60 (`--vault-short-terms`, `--vault-short-min-cosine`; `off` restores the
  old gate). Short queries embed close to many notes. On a full real-vault snapshot, the
  no-memory set's false-injection rate falls from 41% to 31% (12 rows fixed, none broken, exact
  p 0.0005), and no golden-v1 or golden-v3 row loses its injected answer. On the public
  benchmark the injected hit rate is unchanged (0.695). A first draft (2 words, cosine 0.65)
  cut false injection to 26% but cost the benchmark 14 injected hits, mostly short
  cross-language questions, which share no word with their note; the defaults were tuned on
  the benchmark's dev split. Receipts record each row's word count, so `eval sweep` replays
  the rule.

- **The reranker reads the note title, heading path and chunk text** (up to 1,200
  characters), not only the 360-character excerpt the block injects; `--rerank-max-tokens`
  defaults to 512 (was 192). On a full real-vault snapshot, reranking the bare excerpt ranked
  the gold note into the top 3 less often than cosine order (golden-v1 0.714 vs 0.755,
  golden-v3 0.648 vs 0.833); with the context, more often (reranking the top 5: 0.837 and
  0.870). Each set gains 3 rows, not yet significant (exact McNemar p 0.51 and 0.38), so rerank
  rules stay opt-in. Score-only serving (a reranker without rules) is unaffected. Cost: about
  0.75 s for 5 pairs on 4 cores, so a rule needs a sweep on the serving machine first.

### Evals

- **Mining real questions (opt-in).** `quoth sidecar --capture-misses DIR` keeps the owner's
  question text, on the host only (0600 file in a 0700 directory), for likely misses: the
  assistant searched memory within 180 s after a turn that injected no vault evidence
  (`searched_after_empty`), whose pool all failed the gate (`gate_rejected_pool`), or that
  injected evidence anyway (`searched_despite_injection`). Candidates carry the injected and
  search-returned paths as candidate gold, merge identical questions, and are capped at 500
  and 30 days. `quoth eval review DIR --out SET` walks them in a terminal: pick the gold,
  abstain with a reason, edit, reject (the text is deleted) or skip; accepted rows go to a
  private v2 set as `real_user` rows with owner provenance. `--stats` prints counts only. The
  prefetch log stays text-free. Off by default and not in the s6 template.
- **Eval set v2.** Optional row fields, so every v1 row stays valid:
  - all-of evidence `groups` for questions that need several notes;
  - judged look-alike `negatives`;
  - `split` (dev/test) and `cluster`;
  - `hops`;
  - `abstain_reason` (`no_memory_needed`, `not_in_vault`, `false_premise`, `near_miss`);
  - label `provenance` with a review state (drafts and rejected rows are not scored);
  - `paraphrase_of`.

  Receipts add `groups.all@k`, `group_recall@10`, `injected_all_rate`, `negative_leak_rate`,
  breakdowns by split, abstain reason and hops, and 95% Wilson intervals of the headline
  rates (`metrics.ci95`). `eval run --split` scores one split.
- **Paired significance tests in `eval compare`** (`paired`): exact McNemar on per-row
  hits and a sign-flip permutation test on reciprocal ranks, over the rows both receipts
  scored. Reported next to the tolerance checks; they never change the exit code.
- **Suites** (`quoth eval suite validate|run|compare`): one file lists sets with a role
  (`smoke`, `regression`, `quality`, `tune`), so public and personal sets run the same way on
  one target. A quality set fails a comparison only when a paired test is significantly
  worse. `eval compare`'s McNemar tests report `mde`, the smallest change the set can detect.
- **A portable no-memory set** (`eval/sets/no-memory`, 120 rows, English and Russian):
  messages that need no recall, for the false-injection rate on any vault. On a full
  real-vault snapshot, prefetch injected vault excerpts into 41% of them (95% interval 32–50%),
  mostly short conversational turns: 11 of 12 thanks, 13 of 20 greetings, 8 of 10 questions
  about the assistant, but 1 of 24 general-knowledge questions.
- **`eval convert --from private-v2`** turns the private gate runner's
  `real-questions-v2.jsonl` into an eval set v2 (origin `real_user` unless a row records
  one, provenance author `owner`, fixture `private`). Rows the runner never scored
  (no expected paths, adversarial or unanswerable kinds) become abstain rows.
- **Personal suite hook**: `tests/test_personal_suite.py` (marker `personal`) scores the
  suite in `QUOTH_PERSONAL_SUITE` on the snapshot in `QUOTH_PERSONAL_DB` the way the nightly
  gate does, and with `QUOTH_PERSONAL_BASELINE` requires `suite compare` exit 0 against an
  earlier run; skipped when the variables are unset. `eval/suites/personal.example.json`
  shows a personal suite. `eval compare` tolerances accept `excused_lost_gold` (ids whose
  lost gold does not count).
- **A public retrieval benchmark** (`eval/bench`, `eval/sets/bench`, `eval/suites/bench.json`):
  a fictional persona vault of 72 English and Russian notes with look-alike pairs, and 539 v2
  rows. 416 are answerable (47 need 2–3 notes, 78 carry judged negatives); 123 abstain
  (`not_in_vault`, `false_premise`, `near_miss`). Split dev/test by topic cluster. A blind
  check (the same model in a fresh context, without the labels) agreed with 538 of them.
  With BGE-M3 on the test split: vault hit@10 0.99, MRR 0.95, injected hit rate 0.70 (95%
  interval 0.63–0.75), false injection on 42% of abstain rows. A paired test detects about 6
  points there, against about 12 on a 50-row personal set. `eval fixture` now builds a
  fixture without `ledger-seed.jsonl` or
  `telegram.jsonl` (empty ledger and lanes).

### Nightly

- **`refresh-nightly --suite SUITE`** gates the successor on an eval suite instead of a
  gate set plus a private runner: both snapshots are scored on the suite's sets and compared
  set by set. A failing `smoke` or `regression` set holds the switch (`suite_<id>_regressed`),
  a `quality` set only when a paired test is significantly worse (`suite_<id>_quality_worse`);
  `tune` sets are not scored, latency is not gated. Content-only refreshes keep the legacy
  gate's allowances (drops up to 0.03, lost gold excused when its note changed). The suite's
  fixture must be `private` (or `--suite-fixture NAME`). The receipt's `suite` block holds
  headlines with 95% intervals and the paired tests per set; the per-set run receipts stay in
  `<receipts>/suite-runs/<receipt id>/` (newest 14 kept). No Python file is executed.
- `--gate-set`, `--private-runner` and `--quality-set` work as before but cannot be combined
  with `--suite`. `--private-runner` is deprecated: receipts record `deprecated:
  ["private_runner"]`, and a run at a terminal prints a note (a scheduled run stays silent).

## 0.17.1 — one hit per note in the prefetch pool, nightly self-check fix

No index change: 0.17.0 snapshots keep serving, no rebuild. Install the release and restart
the sidecar.

### Recall

- **The prefetch pool holds at most 1 hit per note before any repeat** (`MAX_HITS_PER_NOTE`),
  as the served slots already did. Before, a long note whose chunks all match a query filled
  the 10 candidates a turn judges and the nightly gate scores. On a full real-vault snapshot,
  dense retrieval: golden-v1 hit@10 0.898 → 0.939 (the 0.14 level), hit@5 0.816 → 0.857, MRR
  0.606 → 0.620; golden-v3 hit@10 0.926 → 0.944; injected hit rate unchanged. Same-note
  repeats among injected hits fall from 28 to 4 over both sets, which lowers the
  injected-precision metric (it counts every chunk of a gold note).
- Expected change in gate scores: the candidate list is no longer the plain chunk ranking, so
  a nightly receipt scored before this change and one scored after are not comparable item
  by item. The first refresh after upgrading compares like with like (both sides are scored
  by the running code).

### Fixed

- **The nightly self-check failed on hosts with a model cache outside `$HOME`.** Its
  `quoth mcp` child got only the MCP SDK's default environment, so `QUOTH_MODEL_CACHE` and
  `QUOTH_HOME` were dropped, the tool call failed with `EmbedderUnavailable`, and every switch
  rolled back (`self_check_failed`). The child now gets every `QUOTH_*` variable and
  `HERMES_HOME`. A failed probe call is recorded as `self_check_error` (code and exception
  class, no message text) instead of failing on a JSON decode.

## 0.17.0 — vault exclusion, freshness per hit, opt-in hybrid retrieval

### Index format change: rebuild every snapshot

**The evidence schema and the index-contract files changed. Existing snapshots are
incompatible and cannot be refreshed: build a fresh one with `quoth snapshot`** and switch
the serving pointer to it ([FRESHNESS.md](docs/FRESHNESS.md#rebuilding-across-an-index-change)).
`0001_evidence.sql` was edited in place, so a fresh snapshot has one clean schema.

### Index

- **Exclusion, one path.** `.quothignore` at the vault root (gitignore syntax: comments,
  `!` negation, folder-only `/`, `*`, `?`, `[...]`, `**`, root anchoring) and frontmatter
  `quoth: exclude` keep notes out of the index; `exclude_dirs` in `scopes.toml` and hidden
  names are the built-in defaults that `.quothignore` adds to and cannot override. Excluded
  notes are never read into the index (`vault.py`; ingest and the freshness inventory share
  it).
- **Excluded means purged.** A note that becomes excluded loses every row in the next
  snapshot, current and historical: source, versions, chunks, vectors, entities, lexical and
  link rows (`ingest.purged`). This includes rows earlier releases kept as retired history
  under `ASSISTANT/`. A snapshot holding any row under a built-in exclusion is `invalid`.
- **Rollback re-exposes excluded material.** Older snapshots still hold notes you have since
  excluded; pointing serving back at one serves them again. Delete such snapshots (and
  bundles made from them) once the rebuilt one is accepted.
- **Rules count as vault content.** The manifest records `ignore_rules_sha256`; changing,
  adding or removing `.quothignore` makes a snapshot `stale` (`ignore_rules_changed`).
- **Links table.** Wikilinks, aliases, heading links, embeds and relative Markdown links are
  stored per current chunk (`links`: `target`, `heading`, `line`, `kind`, `status`,
  `target_path`), resolved Obsidian-style on every build: `resolved`, `missing`,
  `ambiguous`, or `excluded` (the excluded note's path is never stored).
- **File facts for staleness.** `source_versions` gains `mtime_ns` and `size_bytes` beside
  `content_hash`, so serving can tell that a note changed since indexing.
- **Recall tiers.** Scopes are declared in `scopes.toml` with `recall = "auto" | "explicit"`
  (`quoth.scopes.recall_tier`, `quoth.scopes.explicit_scopes`); a new `private` scope is
  `explicit`.
- **Manifest `built_at`.** Every snapshot manifest records when it was built (UTC ISO-8601).
- **`quoth snapshot --resume`** continues a killed first build from its checkpoint (same
  target and vault, same code and model digests) instead of failing on the leftover target.
- Bundles carry the `links` table; in a scoped bundle, links to notes outside the scope
  become `excluded`.

### Serving

- **Hybrid retrieval, opt-in** (`--retrieval hybrid`; the default stays `dense`, cosine
  only) for recall and `evidence_bundle` alike (`quoth.retrieval`): BGE-M3 cosine fused by reciprocal rank with the snapshot's BM25 and trigram lists and the notes the
  query names (title, alias or path), so exact names and paths are found. The gate still
  judges each hit's real cosine; a lexical-only hit below the floor passes only when the query
  names its note (gate reason `name`). It is not the default: on the golden sets the
  equal-weight fusion lets the three keyword lists outvote the dense one (golden-v1 hit@10
  0.47 hybrid vs 0.90 dense, golden-v3 0.76 vs 0.93), worst on Russian questions. It stays
  opt-in until the fusion is reweighted and measured.
- **Per-note diversity**: recall serves at most 1 hit per note before any repeat, an explicit
  bundle at most 2; an excerpt repeated at another path is returned once.
- **`evidence_bundle` gains `path_prefix`** (a folder pre-filter, for names shared across
  projects), **`path`** (read one note's chunks in order, optionally `#Heading`: follow a link),
  and **`include_explicit`**. Every hit carries `project` (its top-level folder) and `links`
  (resolved targets as fetchable paths; excluded targets as text only, never a path). A `path`
  that names no served note answers `not_found`, the same for every reason.
- **Freshness per hit**: with `--vault DIR` (sidecar and `quoth mcp`) each hit says `live`:
  `same`, `changed` or `missing`, checked by stat and, only when needed, a hash (at most 10
  stats and 3 hashes per call). Bundle provenance carries `indexed_at` (the manifest's
  `built_at`). The recall block opens its vault section with `Vault indexed as of …`, marks a
  changed note `[changed since indexing: read the live note]` and names a hit's links.
- **Recall tiers**: recall never injects notes of the explicit tier
  (`quoth.scopes.explicit_scopes()`); `evidence_bundle` includes them only with
  `include_explicit`. Both filter before ranking.

### Measurement

- Prefetch-log records carry `snapshot_id`, `retrieval` and the gate settings.
- **Record-only late-tail measurement** (prefetch log schema 2). Each authored turn gets a
  request id before its search is submitted and writes `start` (code digest, config and its
  digest, budgets, gate, k), `submitted` or `busy` (a busy turn starts no job and names the
  running one), `wait` (the effective deadline) and its `prefetch` return line; its evidence
  job writes exactly one `done` line, joined by id in any order: `normal` (the snapshot the
  job searched, raw count, candidate locators and the post-gate would-inject locators with
  the turn's own gate, or `unknown` when the decision needs a rerank that was not computed),
  `exception` (type name only) or `censored` at shutdown. Every line carries the process
  instance; `instance` and `counters` lines (every 300 s and at close: dropped and failed
  lines, jobs in flight, unjoined completions) keep lost lines visible. No query, excerpt
  or claim text, no extra search or rerank, and no change to answers, gates or budgets. The
  0.17 development `late` record is replaced by `done`.
- `eval online` joins each explicit search to its session's last prefetch (`explicit_join`:
  injected, pooled but not injected, never pooled) and reports the late tail of a bounded
  window (`late_tail`; `--since`, `--until`, `--max-turns`): strata by version, code, config
  and snapshot, slow and busy apart, completion against the effective deadline, what 1.5,
  2.0, 2.5 and 2.8 s budgets would add (admissible nonempty vs empty or unknown), request and
  job durations with headroom inside the 3 s client deadline, exact denominators with missing,
  dropped and unjoined lines, and a descriptive note overlap with the next explicit search.
- `eval run` scores the explicit bundle beside the prefetch (`explicit` in the receipt),
  records `config.retrieval`, takes `--retrieval` and `--vault`, and `--trace-out FILE` writes
  a private per-row trace (query, exact recall block, explicit hits) for caller tests;
  `--oracle FILE` joins a caller's oracle source text to it by row id, into a separate
  private file (`--oracle-out`).

## 0.16.0 — one recall path, snapshot admission off the request path

### Recall

Recall takes one decision path: one module for its defaults, one query vector, one lexical
measure, and the gate before the cut.

Expected behaviour changes:

- **The relevance gate is on by default**: a vault hit needs a cosine of at least 0.53 and at
  most 0.15 below the turn's top hit (`recall_defaults.GATE`), on the sidecar and in
  `eval run`. Claims stay ungated. `--vault-min-cosine off --vault-max-gap off` (any gate flag
  takes `off`) restores the ungated block. `eval sweep`'s recommended flags now name every
  threshold that differs from the default, `off` included.
- **Word-matched claims need a content word.** Lexical claim recall (prefetch, `/quoth recall`,
  `ledger.recall`) uses the gate's measure: casefolded, function words of en/ru/pt/de dropped,
  light stems, ranked by the share of the query's content words, then newest. A claim that
  shares only "the"/"is"/"in" (or "это"/"был"/"который") with a query is no longer served, and
  inflected forms match ("квартиры"/"квартиру"). More Russian function words are dropped
  (relative, demonstrative and auxiliary forms).
- **`use_count` counts only injected claims**, after the gate, so junk word matches no longer
  reorder the core block.
- **Gate before the cut.** Each turn judges a pool (the 10 best vault hits, up to 12 claims by
  meaning and 12 by words) and injects the best that pass, so a dropped slot is refilled. With
  rerank rules deciding, only the reranked hits are eligible.
- **The judged text is the injected text**: the gate's word coverage and the reranker score a
  vault hit's 360-character excerpt (what the block shows), not the whole hit.
- **The block says why the vault shows nothing**: `Vault evidence: late …` (slow or busy),
  `… unavailable …`, or `… none above the relevance floor …`. Shown vault evidence opens with a
  standing line that the excerpts are the closest notes found and may not answer the question.
  A turn whose only content is that line now injects a short block instead of nothing.
- **`k_claims` bounds meaning-matched claims too** (before, they were cut at 6 whatever it was).
- **Meaning-matched claims tie newest first**, as word matches do (before, oldest first).
- **The lane floor compares the reported (4-decimal) score** live as on dry runs: a 0.61996
  match now passes a 0.62 floor in both.
- **One query embedding per turn**: the query-vector cache is single-flight, so the owner lane,
  the vault search and the claim index share one embed of a cold query (before, one each).
- **Trace and log fields**: `served` is replaced by `pool` (the candidate was judged for this
  turn); `passed`/`gate` are the gate's decision and `injected` that it reached the block.
  Dry-run `detail` adds `vault_note`.
- **New sidecar flag `--assistant-min-score`** (the assistant lane's floor, symmetric with
  `--owner-min-score`); `eval run --episode-min-score` is renamed `--assistant-min-score`.
- `quoth/recall_defaults.py` holds every recall budget, count, cap and floor; the sidecar,
  gate, reranker, lanes, claim index, prefetch log, `eval run` and `eval sweep` import it, and
  a test checks the numbers in `docs/HERMES.md` and `docs/EVAL.md` against it. Doc fixes: the
  rerank budget and token defaults (0.8 s, 192), the assistant-lane flag, and `score` per
  store.

### Serving

- **Snapshot admission off the request path.** A pointer is watched by a background thread
  that validates and warms a new target while the admitted snapshot keeps serving, then swaps
  it in; request leases never validate. Before, a rejected target was revalidated (sha256 and
  `integrity_check`, about 4.5 s on a 363 MB snapshot) on every lease, and a good one was
  swapped in cold inside a turn. A rejected target is remembered until the pointer or the
  file changes, or 15 minutes pass (then 30, then hourly).
- **Health tells a rejected pointer apart.** `/v1/health` reports `evidence.status`
  `pointer_rejected`, `candidate_stalled` (over an hour) or `watcher_stalled` as red, with the
  reason class and a digest of the target; `quoth health` names them in the `quoth/sidecar` row.
- **A bad pointer at startup no longer crash-loops the sidecar.** It serves claims without
  evidence (health 503) until the watcher admits a valid target. New flag
  `--snapshot-watch-interval` (default 5 s).
- **The reranker retries a failed load** after 1, 5 and 30 minutes, then every 30 minutes;
  `reranker` in `/v1/health` carries `attempts` and `retry_in_s`, and `quoth health` warns
  while it is unavailable.
- **Plugin:** the recall status count includes the owner lane, and an empty core block (the
  sidecar was down when the session started) is refetched at most once a minute.
- **Deploy:** the sidecar s6 template enables the record-only prefetch log under
  `$QUOTH_HOME/prefetch-log` (30 days). The control Compose template mounts the install and
  state at their own absolute paths (`QUOTH_PREFIX`, `QUOTH_HOME`, with optional
  `*_SOURCE` host directories), since a venv does not start at another path.

## 0.15.0 — first public release

quoth is local evidence memory for a personal AI assistant. It indexes a Markdown vault into
immutable, verifiable snapshots, serves cited excerpts through one read-only MCP tool, and
keeps a small core memory that the owner reviews. Everything runs locally on CPU.

This release ships:

- **Evidence engine**: incremental vault ingest by path and SHA-256 that skips hidden folders
  and notes, heading-aware chunks with line locators (long paragraphs cut at sentence ends,
  encoded data such as embedded images left out), local BGE-M3 embeddings on ONNX Runtime of
  each whole chunk under its note title, aliases and heading path, and bounded evidence
  bundles with path, heading, line range, note date and snapshot provenance. The evidence
  database has one schema file (`0001_evidence.sql`) holding vault notes only.
- **Snapshots**: `quoth snapshot` freezes a first snapshot of a vault and `quoth refresh` builds
  its successors as frozen snapshots with a manifest of database, code
  and model digests; `quoth freshness` and `quoth successor` check and replace them;
  `quoth bundle` exports, validates and imports portable full or scoped copies.
- **Nightly refresh**: `quoth refresh-nightly` builds a successor when the vault changed,
  scores it against the serving snapshot, switches a serving pointer atomically only when it
  passes, and writes receipts and a heartbeat (`quoth heartbeat`).
- **Read-only MCP**: `quoth mcp --db PATH` registers exactly one tool, `evidence_bundle`,
  with bounded, described inputs and an `answer_use` caller contract.
- **Core-memory ledger**: typed claims with origin and authority, quote verification
  against the agent's chat history, write-time reconcile, bitemporal history that never
  deletes, guided review with turn-bound approvals and undo, and a published core block
  (`quoth ledger`).
- **Episode lanes**: searchable records of what the assistant said and what the owner wrote
  (`quoth episodes`).
- **Sidecar and Hermes plugin**: `quoth sidecar` serves core, recall, evidence, review and
  lanes over a Unix socket (`quoth-sidecar/v1`); a stdlib-only Hermes memory provider with
  four tools, a `/quoth` command and two skills (`quoth hermes-plugin install`).
- **Relevance gate and reranker**: optional thresholds on cosine, word overlap or a
  cross-encoder (`bge-reranker-v2-m3`) for what recall injects (`quoth rerank check`).
- **WebUI panel**: read-only memory views for the Hermes WebUI (`python -m quoth.control`).
- **Evals**: eval set v1 with a JSON Schema, a harness that scores the real prefetch path,
  receipts, compare, threshold sweeps and an online prefetch-log readout (`quoth eval`,
  `quoth.evals`), plus a public synthetic fixture.
- **Operations**: `quoth health` for host monitors, deployment templates in `deploy/`, and a
  CI workflow with hash-locked wheel installs, a security job and a gated release guard.
- **Models**: `quoth models fetch` downloads the pinned BGE-M3 and reranker files and keeps
  each only if its SHA-256 matches; nothing downloads at run time. A Docker image
  (`compose.yaml`) runs the real-model tests and evals with models in a volume.

Snapshots and evidence databases built by earlier development versions do not open with this
release (new schema, chunker and embedder input). Rebuild them with `quoth snapshot`; the
steps are in [`docs/FRESHNESS.md`](docs/FRESHNESS.md#rebuilding-across-an-index-change). The
ledger and the episode-lane databases keep their data and need no rebuild.
