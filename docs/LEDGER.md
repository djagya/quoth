# Core-memory ledger

The ledger is the assistant's mutable core memory: typed claims, reviewed by the owner,
compiled into a short block the assistant loads every session. It is its own SQLite file
(`$QUOTH_HOME/ledger.db`, schema `quoth-ledger/1`, migrations in
`src/quoth/ledger/migrations/`) beside the evidence snapshot. It never writes to the vault
or to a snapshot.

## Where a claim comes from

Every claim records its `origin`; recall and the core show the derived `authority`.

| `origin` | `authority` | Meaning |
|---|---|---|
| `owner_statement` | `owner` | the owner's own words in a chat message, quote-verified against Hermes `state.db` |
| `owner_note` | `owner` | something a note of the owner's says (`evidence_locator` = the vault path; with `auto`, the quote is verified in that note of the serving snapshot) |
| `assistant_proposal` | `assistant` | the assistant's inference; served only after the owner accepts it, and marked `[inferred]` in the core |
| `imported` | `imported` | text imported from another memory (`quoth ledger seed`; releases up to 0.22 also copied Hermes built-in MEMORY/USER writes) |

The caller never chooses `owner_statement`: the sidecar sets it only when the quote is found,
in the calling session or in the message the proposal's `locator` names.

**Quote verification** (`ledger/authored.py`) reads only `role='user'` rows of the calling
session (Hermes source `telegram`), active or compaction originals, after stripping runtime
wrappers, reply context, captions and attachments. The owner's words end where the message's pictures begin: Hermes
writes what it recalled behind them. A compaction carrier (a row holding the summary and the
turn it carried) gives the turn after its one end marker, or before its merged delimiter; a carrier with two
end markers, a message with an image description, and an inlined file give nothing. Turns Hermes injected itself (scheduled
deliveries, notices, internal notifications) are never authored. The quote (8 to 500
characters) must appear in the authored text after NFC and whitespace normalization. The
claim's locator is `hermes:<session_id>:<message_id>`.

## Kinds

`identity`, `preference`, `consent`, `correction`, `environment`, `person`, `taste`,
`project_state`, `episode`, `pointer`. Imported text arrives as `unclassified` and must be
given a kind before it can be accepted.

## When a fact became true

A claim's `valid_from` is the date it became true in the world. The proposer gives it
(`valid_from`, a date or an ISO time, UTC unless it says otherwise; more than a day ahead is
refused), else the sidecar takes the date of the cited source: when the owner's message was
sent, or the cited note's validated writing date (filename date equal to its `created`).
Without either, it is the time the claim was proposed (`recorded_at`). It is stored beside
`recorded_at` (when memory recorded it) and `evidence_locator`, and an edit keeps it. Recall and the
core show a date given as a day, or an earlier day the owner's words restated it
to ("The same fact again"), as "since 2026-12-09" (when the fact began). A date with a time of day
(a message's send time, or when the claim was proposed) reads "said on 2026-12-09" for the owner's chat words
(`owner_statement`), the day they were said, and "noted on 2026-12-09" for anything else (an undated note, the
assistant's own words, an import). A day shown is the day in the server's time zone: a message sent at 00:30 shows
the day it was sent, and a date given as a day is that day everywhere. The review card and
`digest bucket=unreviewed` give the bare date ("since 2026-12-09" on the card) either way.

**Upgrades.** Every upgrade is one way (an older release never opens a ledger a newer one migrated, and there is
no rollback): back up `ledger.db` before each deploy, with SQLite's backup API (`sqlite3 ledger.db
".backup ledger-<date>.db"`) or a file copy while quoth is stopped. Migration 7 clears the ends and successors
earlier releases stored on accepted claims (an end the owner made by forgetting stays): the upgraded ledger has the
same current values, and its past values show the ends their subject gives them (below). It also drops
`superseded_at`, so a sidecar of an earlier release still running on the file serves past values as current and fails
when it stores an end: stop it before the new release opens the ledger. A read-only reader refuses a ledger not upgraded yet ("ledger is older than
this code"); the new sidecar upgrades it when it starts (`quoth ledger health` does too, when no sidecar runs). A ledger 0.19 left is also
dated once: its claims by when they were proposed instead of accepted (an edit by its original), and the values of
each instant filed in the order they stood, the current one last (`day_place`). SQLite's `user_version` marks that
it ran. Subjects that links join keep one current value, so that can end values 0.19 kept current side by side.

A claim belongs to a **subject**: the claims sharing its `subject_key`, plus any linked by
`supersedes` (an explicit replacement joins its target's subject, and keeps its own
`subject_key` when it has one; an edit rewords a value of
its subject). Only claims that stand join subjects together: accepted ones, and a pending claim the owner's
accepted edit rewords, unless the owner forgot the value, whichever of its wordings made the link. A pending claim's
link waits for the owner, and a dropped, expired or forgotten claim joins nothing, so removing a
replacement that linked two subjects leaves each on its own. A subject's current value and past values are read from
one source each time they are shown and never stored (`ledger.core.timeline`): its accepted claims ordered by `valid_from` (a date is its midnight, UTC: "2026-12-09" comes before
"2026-12-09T14:32", and two values dated "2026-12-09" are one instant, a tie), then by their place
among that instant's values:

- the newest value is current; each older one is a past value that ended where the first of the values after it is
  shown to start, never before its own start, and was replaced by the next one. Every reader gets these as the
  claim's `valid_to` and `superseded_by`; the stored columns hold only the end of a claim the owner forgot and
  the claim that expired a pending one;
- an owner's edit rewords a value: the old wording is not a value of its own;
- a value that a standing value (accepted, not forgotten) names in `supersedes` (any wording of it) is
  placed just before it when that one is placed at or before the named value's date: a correction
  ("I moved to Berlin in March", dated before the value it names) replaces what it names, which then never held: it
  is shown ending the day it began. A correction dated after what it names
  places nothing: both sort by date, so a backfilled value dated between them lands between them
  (0.19 linked each value of a key to the one before it). An older date with no link is history. A
  correction dated before what it names is never added unreviewed (`dated_before_named`): the owner
  confirms it. Drop or forget a correction dated before what it replaced and that value stands
  again; a newer correction forgotten leaves nothing current, like any forgotten value;
- a value the owner forgot keeps its place: nothing older comes back, and it is never shown;
- a value's place among the values of its instant is filed once, when it is accepted (`day_place`),
  and kept by each of its wordings (the pending one an edit reworded too): last (the newest of the
  instant) when it names one of them in `supersedes`, its first wording states no date (the clock
  dates it, so it is the newest) or the instant's last value was forgotten; otherwise first, under
  the value that stands. The values it is filed against include ones an undo returned to
  review (they hold their place). Nothing later re-decides it: dropping or undoing a later value,
  forgetting the one that stood, or accepting a value again after an undo never lets arrival
  order pick between two values of one instant.

So for facts with their own dates, the order in which they arrive, are accepted, dropped or
undone does not matter: a backfill of old notes after today's chat leaves today's value current
and files the old ones under it by date, and when the current value leaves memory, the newest
remaining one stands. (One exception: a page that repeats a value for a day memory shows it on is not stored, so a value
that turns up later and starts before that day hides the return until the page is read again.) An earlier-dated proposal never expires a later-dated pending one with
the same key (a pending claim without a date counts as dated when it was recorded, and a proposal without
one as dated when it is proposed: it never expires a later-dated pending claim). Two values
one source gives a subject at one instant are the exception: the second is the current value
only when it names the first in `supersedes`; otherwise it waits for review (below).

### The same fact again

`propose` looks a proposal up once, among all claims with the same words (case, whitespace and
final punctuation folded) or a quote that overlaps its quote (every word of the shorter quote when it has at least four, or five
words in a row that make up 60% of the shorter quote's words, or eight words in a row; case and punctuation
folded; any source), whatever their status:

- **The same words as a current claim, or as a live value dated the same day** (live: a pending
  current claim, or an accepted value the owner has not forgotten, followed through the owner's
  edits to its last wording): `noop_duplicate`, and nothing is stored. A re-run of a day, or the
  owner saying it again, adds nothing, and a re-run of the words an owner's edit replaced leaves
  the edit standing.
- **The same words as a past value, dated on a day memory shows that value for**, before the day it ended:
  `noop_duplicate`. So a second backfill over the same pages stores no copy of a value replaced since. The words must be the
  value's latest (not a wording the owner's edit replaced), and a proposal that names a claim in `supersedes` is a
  correction, never such a repeat. Any other day, the day it ended included, and a note without a date are news, decided by the
  rules below: "Lives in Brask" dated in a month memory shows Quendorf for is a second stretch in Brask.
- **The same words for the same day, from the same source, as a card that a newer one ended** (latest wins, below):
  `noop_duplicate` while that newer one waits. So pages read again and again leave the cards they left before. Once the owner
  has decided on the newer one, its source brings the card back. Another source is news: nobody decided on that card.
- **The same words, in the owner's verified words, dated earlier than the claim it repeats** (a
  backfilled morning page saying again what a later chat said): still `noop_duplicate`, and the
  claim's dates, its review status and which value is current stay exactly as they were. One
  `restated` event on the claim records the earlier date, the proposal's `evidence_locator` and its
  origin; the reply carries `restated` (that date), and the core shows it. It takes what an auto-add takes: an
  `owner_statement`, or an `owner_note` whose quote was verified, and words, a quote and a source with
  no history but live values (below). Anything else (an inference, an import, an unverified note, a
  note of the explicit recall tier in the sidecar, the same or a later date, words the owner dropped
  before) is a plain re-proposal (`propose(restate=False)`). Dates compare as
  instants (a date is its midnight, UTC).

  Recall, the review card, `digest bucket=unreviewed`, the past values and the control panel show a
  value **since** the earliest of its own date and the dates it was restated to (through the owner's
  edits) that no other value of its subject reaches: none dated before it, or of its instant and
  filed under it, starts at or after that date. A past value is shown until the next value is shown
  to start. This is read each time and never stored, so a value
  that arrives later between a restated date and the value's start just moves the shown "since" to
  the first restated date after it.
- **A quote that overlaps a live claim's quote** (equal, held whole when it has at least 4 words, or a long shared run), in other words (a message Hermes copied when it
  compacted the chat, a message sent again, a note and a message saying it alike): stored, pending
  (`same_quote`); it expires no pending proposal. The owner tells whether it is the same fact.
- **Words, a quote or a source with any other history** (a claim with the same words, an
  overlapping quote or the same source (`evidence_locator`: any row of the same message, below), is not a
  live value: rejected, expired, forgotten, or a wording an owner's edit
  replaced, whether or not the edit still stands; any words, any subject): the proposal is stored
  but stays pending (`auto_refused` = `has_history`). Auto adds only when nothing about these
  words, quote or source has a history other than a live value; anything else waits for review,
  from a re-run, another message or a backfill. An owner's correction counts as a removal.
- **The same source gave another live value of the same subject key at the same instant** (the
  same day), in other words, and the proposal names no `supersedes`: stored, pending
  (`same_source`); it expires no pending proposal of that key. Quoth cannot
  tell a rewording from a second value, so the owner decides; nothing is dropped. With an
  explicit `supersedes` it is a new value like any other. The instant is compared by day
  ("2026-12-09" and "2026-12-09T14:32" are one instant).
- **Another value of the subject dated at the same instant as its current value, or on the same
  day (in the server's time zone) when either is only a date** (any source: a morning page's date and a chat message of
  that day, for one), and the proposal names no `supersedes` for it: stored, pending
  (`same_date`). Which of the two is later is not in the dates (a date is its midnight, so a
  message at 00:30 would otherwise beat the page by a rounding), so arrival order never
  settles it: the owner decides. Two timed values of one day follow the clock. When
  the owner accepts it (or edits it, then accepts), it is filed under the value that stands,
  which stays current, and kept as history from that day, unless it names the current value in
  `supersedes` (then it is filed last and replaces it).
- Otherwise it is a new claim (the decisions under "Write-time reconcile").

## Auto-add

A proposal with `auto` is accepted at once, without review, when the owner's own words
verify it: an `owner_statement` (the quote is in an owner-authored chat message) or an
`owner_note` whose quote lies within that note's indexed text in the serving snapshot
(across passage boundaries). Inferences and imports with `auto` are refused (`auto_needs_owner_words`); an
unverified quote is refused (`quote_not_verified`); an `owner_note` with a quote is verified
even without `auto` when the caller can check notes (the sidecar; the CLI records it unverified). The claim stays pending whatever `auto` says, and the result carries
`auto_refused`, when it is a `consent` claim or its subject's current value is one
(`consent_needs_review`: a consent memory grants permission to act), for `has_history`,
`same_quote`, `same_source` and `same_date` (see "The same fact again"), for `dated_before_named` (it names
in `supersedes` a claim dated after it: the owner confirms the correction), for `reviewed_value` (it would
replace a value the owner reviewed; one dated before that value is added as its history), or, in the sidecar, when the
note is of the explicit recall tier (`private_note`). The sidecar refuses `auto` for a cited
note without a checked date unless `valid_from` is given (`valid_from_required`). Duplicates
go through the reconcile below first. When `auto` was asked for, the claim's `proposed` event records the outcome:
`auto: true`, or `auto_refused` with the code. A `private_note` refusal is not recorded: the sidecar turns `auto`
off before the ledger sees the proposal, so only the reply says it.

An auto-added claim is **unreviewed** (`auto_accepted` = 1 and no `reviewed_at`): recall
serves it at once, with its date; the core block carries it only when the scheduled job picks
it, marked `[unreviewed]` (see Compile), or once the owner reviews it before the first pick.
The owner's `accept` marks it reviewed (event `reviewed`; `undo` makes it unreviewed again);
the owner's `reject` drops it (`rejected` with `was_auto`; `undo` puts it back, unreviewed),
and what it replaced stands again; an `edit` rewords it in the owner's words, reviewed (`undo`
of the edit brings back the original, still unreviewed). Recall marks an unreviewed memory `[unreviewed]`. Claims auto-accepted by earlier releases carry `reviewed_at`
and stay in the core. Health counts `unreviewed`.

## Write-time reconcile

`propose` refuses a text or quote that holds a credential, and `suggest` and `edit` such a rewrite (`credential`:
`quoth.redact`'s patterns, an IBAN included, where the value looks like a secret: a plain word after a label, as in
"password manager" or "the password is long", passes unless a ":" or "=" gives it as the value or it is quoted, and digits count only as a card number, by its start, length and check digit), since nothing in the ledger is ever deleted; `seed` leaves
such rows out and counts them. Then it decides before inserting:

| Decision | When |
|---|---|
| `noop_duplicate` | the same words as a current claim, as a live value dated the same day, as a past value memory shows for that day, or as a card of that day that a newer one ended ("The same fact again"); counted as a re-proposal. With `restated` (a date), the owner's verified words dated it earlier: recorded, shown, nothing moved |
| `replace_pending` | a pending claim with the same `subject_key` exists and is not dated later; it expires (latest wins), unless the proposal itself waits as a copy (`same_quote`, `same_source`) |
| `supersede_proposed` | its subject has a current accepted claim (the same `subject_key`, or explicit `supersedes`); on acceptance the dates decide which is current, except that one named in `supersedes` is always replaced |
| `add` | otherwise |

The response lists up to 3 `closest` current claims (word overlap ≥ 0.35), so the proposer
or the reviewer can supersede or merge instead of duplicating.

## Nothing is deleted

Claims are bitemporal (`valid_from`, `valid_to`, `recorded_at`). Forgetting
and expiring set fields, and replacing a value sets none; triggers refuse `DELETE` on claims, any change to a claim's
content, and any update or delete of `ledger_events`. An edit creates a new accepted claim
that supersedes the old one. Every decision is appended to `ledger_events`.

## Presort suggestions

`claim_suggestions` holds non-binding suggestions per pending claim: `accept` (optionally
with a kind and a cleaner rewrite), `reject`, `duplicate` (of a current claim), `stale`,
`keep`, or `covered` (the owner's notes already say it; carries the vault
`evidence_locator`). A suggestion may carry a `topic` (up to 40 characters). The latest
suggestion per claim wins; a re-suggestion without a topic keeps the previous topic.
Suggestions never change a claim.

The assistant records them with `review_claims action=suggest` (no approval needed). The
owner confirms a batch with `action=apply`: accept becomes an accept (or an edit when a kind
or rewrite is suggested); reject, stale, duplicate and covered become rejects with the
reason in the review note; keep stays pending.

## Guided review

The `memory-review` skill has the assistant do the sorting and the owner answer in a small
grammar: "ok", "ok, drop 3 5", "3: new text", "skip", "stop", "undo".

**Approvals are bound to the turn.** Every decision (`apply`, `accept`, `reject`, `edit`,
`forget`, `undo`) needs `approval_quote` from the owner's message that opened
the current turn: the chat's newest message, which must be the owner's own (an injected one makes it fail) and have no
completed reply after it. A message is read from the first row that holds it, as it was sent: its words, its time and its
place. The rows a compaction writes are never read, however often it runs, for Hermes gives a message one `message_uid` and
keeps it in every copy. So a message that got no reply and the next one, which Hermes joins into one row, stay two, and
only the last is current; quote that one alone. A Hermes without `message_uid` (from before late
September 2026) approves nothing by chat: update it first. And a message approves only what was recorded by the second it was sent: a decision on a
claim (or, for `apply`, a suggestion) recorded later is refused whole (`recorded_after_approval`), so the
assistant cannot propose something and accept it on the same "ok".

The guard proves whose words they are and which item they name; the assistant judges what they mean ("3: not relevant" is a
remark, and the skill has it ask). So an assent or a drop, which reaches items the owner did not type, is refused on
any word it does not know, and the text of an edit is taken as written. What the message must say:

| Decision | The message must be |
|---|---|
| `apply`, `accept`, `reject` | the whole reply, parsing as the grammar: an assent word ("ok", "yes", "go ahead", "да, всё верно", 👍, …), optionally ", drop N …" ("but drop N" too), then any "N: text" edits. A negation anywhere outside an edit's text ("no", "not", "don't", "stop", "skip", …) approves nothing, except "no, 3: new text", which edits 3. Before an edit, an assent or a drop counts when at most a "but" or an "and" follows it ("да, но 3: …"); with any other words ("ok, except 3: …", "ok, change 3: …", "ok, all but 3: …") the reply approves the edit alone. `apply` and `accept` need the assent; `reject` needs "drop N" with no more ids than numbers; a reply of only "N: text" edits approves only edits |
| `edit` | in the same grammar, with the owner's own "N: text" (item N of the round) or "#N: text" (memory N); the new text must be theirs (case, spacing and outer punctuation aside). Any words may stand before it ("update 3: …") but a refusal, or a word that drops, forgets or undoes. Edits are parted by a line, ";", "," or a full stop. A text of review words alone ("3: no", "3: ok", "3: удали это"), or with a clause of them that refuses or drops ("3: tea, not 4", "3: tea; drop 4"), refuses the whole reply; "not 2018" is part of the fact. "8:30" is a time, never item 8 |
| `undo` | an undo word alone ("undo", "отмени пожалуйста", …) |
| `forget` | a quote of 8 to 500 characters from the message. When the message names any memory by "#N", only one of those ("forget #12", "#12: forget", "забудь #12"). Any words may stand beside the number; the assistant judges what they mean. In a reply with a round's numbers alone, one text must drop or forget ("1: forget this one"). The result's `restored` lists the memories the forgotten one had replaced that are current again |

Assent, drop, negation and undo words are listed in `ledger/authored.py` (English and
Russian). An assistant text row written in the middle of a turn makes later decisions in that turn
stale (fail closed).

**One message, many rows.** When Hermes compacts it hides a message's row and carries the message into a new one, where it can
join a neighbour to it, or write the assistant's reply as a user row. So whose words a row holds is read in one place
(`authored._Sent`), for approvals, quotes and `owner_messages` alike: from the first row with its `message_uid`, as the message
was sent. A copy without that uid (Hermes's `/branch`, a compaction before late September 2026) is known by its time and the
words it begins with (two messages with an id each from the chat platform are two; Hermes's note on a turn a restart cut, under its message's id, is that message). A quote that is only in a neighbour, in replied-to text or in the assistant's reply is not the owner's.
Nor is anything in a message whose first row already holds another one, or a second reply's header (whose words are whose is
not known there: Hermes's `/retry` stores such rows anew) or a notice of Hermes's, or in a `/branch` copy with an empty line in it
(Hermes joins two messages with one, and the copy does not say so; a reply has one too) when no message that a `/branch` did not copy holds the same words, or in a reply that holds `"]` and an empty line
twice, wherever they stand, or ends with `"]`: the end of the quoted text is not known then. (A reply by voice is one, in the wrapper Hermes used until
the summer of 2026.) Ask the owner to say it again. A joined message sent again with `/retry` is a new one, all of it the owner's: nothing in it tells.
Hermes also writes user rows of its own and marks most of them (`display_kind`). A copy that lost the mark (`/branch`) is
known by the marked row of its time; those Hermes never marks, by their first character: once the sender's tag and Hermes's
wrappers are cut, a message that begins with a bracket and a Latin letter or a slash is Hermes's, a link and a
label of one word (`[TODO]: text`) aside. The few it writes without a bracket are listed by name (`HERMES_PROMPTS`, `_COMMAND`). After a Hermes upgrade, check four lists in `ledger/authored.py` against its
source: that one, its marks (`INJECTED_DISPLAY_KINDS`), the marks `SENDER_TAG` leaves out, and the notes Hermes puts before the owner's text
(`STRIPPABLE_RUNTIME_NOTE_PREFIXES`, `_PREFACE_RE`): a message behind a new one is not listed. Check too that it still joins two messages with an empty line. A bracket the owner begins a message with
is taken for a sender's tag (`[word] text`: the text is listed) or for Hermes's (not listed), a time (`[10:30]`) and a `[[page]]`
aside, and a last line of theirs that is a bracket whole is cut; other brackets are theirs.
A memory cites the row its message was sent in, whichever row or session the proposal named (message ids are unique), and
the message can be quoted while any of its rows is visible. Every row of a message counts as one source (`has_history`, `same_source`,
`cited_by`), hidden and joined rows included. Nothing is stored for this, so a claim citing any copy keeps its links. A decision is recorded under the approving message's first row, and its cap counts there. `undo` reaches the
message sent right before it in the chat, also across a Hermes `/branch` or `/new`, by its first copy. It passes over what Hermes marked as written
by itself (`BY_ITSELF_KINDS`) and stops with `nothing_to_undo` at anything else whose words are not known (a joined row, a file
without a caption, a command, a scheduled report or a `/goal` step, which Hermes does not mark, a `/branch` copy of a marked row, which has no mark, also one older than the "ok"): it never undoes an older one instead. One "undo" undoes one message, however often it is called. A message taken back with Hermes's
`/undo` is passed over unless it decided something. The todo list Hermes appends to a message at a
compaction is cut: it is not the owner's words. `owner_messages` lists a message once, by the row it was sent in.

**Presort assist** (`action=assist`, read-only): near-duplicate clusters among pending and
accepted claims (BGE-M3 cosine ≥ 0.85) and, per claim, its top vault hit (locator, score,
a 200-character excerpt). One call does at most 8 seconds of work, one assist runs at a
time (`assist_busy`), and it yields (`complete: false, yielded: true`) when another
session's turn queried in the last 20 seconds. `next_offset` pages through the queue.

**Digest** (`action=digest`, read-only): pending counts by suggestion and by topic, the plan
(`cleanup` = duplicate + covered + stale + reject, `to_read`, `unsorted`,
rounds of 10), each junk bucket's `count` and `stamp`, and one group of numbered items
(`topic=…`, `bucket=…`, or by default the first topic with something to read).

**Duplicates fold into a claim that stays.** Applying a `duplicate` needs its target to be
accepted and current, or pending with a current `accept` suggestion; otherwise it stays pending
(`duplicate_target_not_kept`).

**Dropping a claim drops its confirmed copies.** They were rejected when the owner confirmed them (`duplicate_of` in
the event) and stay so: only the claim's own rejection is written. Each reject result carries `family: {ids}`, the
claims rejected as a duplicate of it or, transitively, of one of those. A copy that is pending is a claim of its own and
is dropped by itself: one that only has a `duplicate` suggestion, and one a release before 0.18.1 returned to review. A
repeat of the same reject is refused per id (`not_pending`) and writes nothing.

**A replaced original restores copies.** When a pending original ends without the owner's decision
(replaced by a newer proposal for its slot, latest-wins), its rejected copies return
to pending in the same transaction (`restored`, `target_dropped`): the owner confirmed them as
the same fact, never that the fact is wrong, and nothing else would keep it.

**Bucket apply** (`action=apply bucket=duplicate|covered|stale|reject
bucket_stamp=…`) applies exactly the bucket the owner saw: the stamp must still match
(`bucket_changed`), a bucket over 200 is refused (`bucket_too_large`), and buckets that add
memory (`accept`, `keep`) cannot be applied blind. A bigger bucket goes by `ids`, a page per
reply. One approving message
decides at most 200 claims (`approval_cap_reached`).

**Batches and undo.** Every decision records its batch, the locator of the approving
message (or a review-card tap, `tap:<card>:<n>`). `action=undo` reverts only the batch of the owner's message right before the
"undo", so one reply that led to several calls is undone as a whole. Rejected and accepted
claims return to pending (pending claims an accept expired come back; a dropped auto-added
claim returns to memory, unreviewed); a claim an edit created is rejected and the claim it
reworded stands again. A batch holding a
`forget` is refused (`not_undoable`); a claim the owner forgot or edited since
is left alone (`changed_since`); a second undo finds `nothing_to_undo`; an undone message
cannot approve again (`approval_spent`).

**The sidecar republishes the core.** With `--core-dir`, the sidecar compares the published core with the ledger
(see [Core freshness](#health)) when it starts and after every proposal, core pick, review decision and undo, and
publishes it again when they differ, at the budget `/v1/core` serves. The reply then carries
`core: {"published": <sha256>, "claims": <n>}`, or `core: {"error": "publish_failed", "reason": <exception class>}`
when publishing failed: the decision stands, and the next one tries again. No `core` in the reply means the core did
not change. Health shows the last attempt (`core_publish`). Without `--core-dir` the core is compiled live and
nothing is published.

### Unreviewed memories in bulk

`digest bucket=unreviewed` lists the auto-added claims the owner has not reviewed, in the
order they became true, numbered from 1, `limit` (up to 50) per message: `{n, id, text,
kind, since}`, plus `until` and `replaced_by` for a past value. The top-level `unreviewed`
counts them. The owner answers in the same grammar: "ok" is `accept` of every item shown
(kept, reviewed, and from then on in the core), "drop 3 5" is `reject` of those (dropped), "3:
new text" is `edit` (current items only; a past value is kept or dropped). On Telegram,
`/quoth review` shows the same memories one at a time with Keep, Drop, Skip and Undo buttons
([review card](HERMES.md#review-card-quoth-review)); each tap is one `accept`, `reject` or
`undo` whose batch is the tap (`tap:<card>:<n>`).

## Serving

Recall returns accepted, current claims only (auto-added ones included); pending proposals
are never served. The
sidecar ranks accepted claims by meaning (`claim_index.py` keeps their BGE-M3 vectors in
memory) and puts claims at cosine ≥ 0.5 first, then word matches.

### Past values ("what was it before")

A **past value** is an accepted value of a subject dated before its current one (see above),
so it has an end and a value that replaced it.
Recall serves past values only on a turn that asks about the past, and only under the
current claim that replaced them (`ledger.core.history`, `quoth.history`):

- **What counts.** Only accepted values that a newer accepted fact superseded. An owner's
  edit (`proposer = review_edit`) rewords the same value, so the old wording is never a past
  value of its own: the walk follows it as the same value (shown in its latest wording,
  valid from its first wording's date). Forgotten, expired and pending claims are never past
  values; the walk stops at them. An auto-added value the owner dropped is skipped and the
  walk goes on to the values before it.
- **When.** A small lexical detector of past intent (English, Russian, German: "before",
  "used to", "previously", "earlier", "back then", "what was", "раньше", "прежде", "до
  этого", "früher", "vorher", "damals", a past year such as "in 2019", a past ISO date).
  Weak words ("before", "earlier", "раньше", "früher", "vorher") count only next to a
  past-tense verb in the same sentence, so "Before I go, where do I live?" is not a past
  question. Callers override it with `include_history` (true forces, false turns it off).
- **How.** Read from the subjects of the turn's pool claims (`timeline`), only on a past turn. Past values are
  ordered by `valid_from`, and each one's end is when the next newer value began. A past value shares its current
  claim's gate verdict and counts toward the same claims cap (6), right after its current
  claim, newest first, at most 3 per claim.
- **Shown as past.** An indented `previously (from 2026-03-01 until 2026-10-01; replaced by
  #15, not current): …` line under the current claim. The dates are when the value held
  ([When a fact became true](#when-a-fact-became-true)).

The owner's `/quoth item N` still shows any claim's whole trail, past values or not.

`compile-core` renders accepted current claims of the core kinds (episodes and consent never), each
exactly as stored and dated `(since YYYY-MM-DD)`, `(said on YYYY-MM-DD)` or `(noted on YYYY-MM-DD)` as recall shows it, by section (corrections
first), up to `budget × (1 − headroom)` characters (default 6000 × 0.8 = 4,800). In order:

1. reviewed corrections;
2. the claims a scheduled job picked, in pick order (below); before the first pick, the other
   reviewed claims by (kind, id) instead.

A permission or boundary for the assistant (`consent`) stays out: it belongs in the
assistant's skills. A `consent` claim still waits for the owner's review and is still
found by search.

Picks are added one by one against the limit: a pick that does not fit is skipped
(`dropped_ids`), and a later, shorter pick may still go in. A picked claim that is no longer
current, whatever ended it (an edit, a newer value, a drop, a forget, an undo), leaves the core, and the newest
reviewed value its subject has now, if any, takes its place; an unreviewed one waits for the next
nightly pick. Unreviewed claims carry `[unreviewed]`, the assistant's reviewed inferences `[inferred]`. `--publish DIR` writes `core-<sha12>.md` and `.json` (mode 0444), each
as a temporary file renamed into place (a write cut short changes nothing and blocks no later publish),
repoints `core.md` and `core.json`, and records the version in `core_versions`. The
sidecar serves `core.md` from `--core-dir` and republishes it whenever it no longer matches the ledger.

**Core picks.** Which memories fill the core is picked by a scheduled job (the assistant's
nightly memory job), never by hand and never in a chat; quoth only renders what was stored.
`review_claims action=core_input` returns the job's input a page at a time (`offset`,
`limit` up to 200): the accepted current core-kind claims that do not go in by themselves,
`{id, kind, since, reviewed, text}` by (kind, id), with `total`, `room` (characters left after
the header and corrections), `stamp` (first page only; when accepted memory last changed: the newest
ledger event other than a proposal, a suggestion, pending expiry or a pick) and the stored
pick with its `at` and `seen` (a job skips when `stamp` is not after `picked.seen`).
`action=core_pick` takes `ids` (best first, up to 200; more is `too_many_ids`) and the `stamp` the
job read on its first page (`stamp_required`, `invalid_stamp`); the sidecar accepts it only from a scheduled-job context (Hermes cron, `agent_context`
`cron`) and refuses it everywhere else, the owner's own chat included
(`core_pick_requires_scheduled_job`). Each id that is not an accepted current claim of a core
kind, or that goes in by itself, is refused on its own (`not_found`, `not_current`,
`not_core_kind`, `always_in`); the rest are stored as a `core_picked` ledger event
`{ids, seen, refused}` (the newest wins; nothing is stored when every id is refused). `seen`
is the stamp sent back, never later than the newest change (a made-up future stamp cannot hide
changes), so a memory added or changed while the job ran is newer than `seen`: the next night's job
does not skip, and health counts it.

## Health

`quoth ledger health` is red (exit 1) when more than 40 claims are pending or the oldest is
older than 14 days (`--max-pending`, `--max-age-days`). It also reports pending by kind, the
unreviewed auto-added claims (`unreviewed`, never red), and 7-day counts of proposed,
re-proposed, accepted, auto-accepted, rejected, superseded, forgotten and undone
claims. The sidecar's `/v1/health` uses the same rule.

**Core freshness.** With `--core-dir DIR` (and in the sidecar whenever it runs with
`--core-dir`), health compiles the core in memory, writing nothing, and compares it with the
published one (`DIR/core.md` and its manifest `DIR/core.json`):

```json
"core": {"status": "red", "reason": "core_stale", "published_sha": "<sha256>",
         "missing": 1, "extra": 0, "compiled_at": "2026-11-06T09:00:00.000Z"}
```

The core is stale when `core.md` is not the compiled text, or the manifest names another sha256 (the text holds
nothing that varies with the clock, so this also catches a pick that was never republished, a
budget change and a changed date or header). `missing` counts the claims the core would carry
now that the published core does not; `extra` counts the claims it carries that it would no
longer carry. Both are for display: a change that moves no claim in or out shows 0 and 0 and is
still stale. Counts only, never claim text. A red core adds its reason to `reasons` and turns the whole check red:

| Reason | When |
|---|---|
| `core_stale` | the compiled core differs from the published one |
| `core_unpublished` | nothing is published in `DIR` while accepted core claims exist |
| `core_unreadable` | one of `DIR/core.md` and `DIR/core.json` is missing, or cannot be read |

The budget compared is `--core-budget` (in the sidecar, the budget it serves), else the
published manifest's. Publishing again (`compile-core --publish DIR`, or the next decision by `quoth ledger` or
through the sidecar) turns it green.

**Core picks health.** Health always reports the stored pick (counts and times only):

```json
"core_picks": {"status": "green", "picked_at": "2026-12-17T03:00:00.000Z", "age_days": 0.3,
               "behind_days": 0.0, "picked": 52, "refused": 1}
```

`behind_days` is how long the oldest change to accepted memory after what the pick had read
(its `seen`) has waited for a new pick; above 2 days the check is red (`core_picks_behind`). Before the first
pick it is green: the core is then the reviewed-only core.

## Proposal audit

`deploy/diagnostics/quoth-proposal-audit.py` measures where rejected proposals come from. It
uses only the standard library (python3 ≥ 3.9), opens the ledger with `mode=ro`, and prints
one JSON document with counts only: no claim text, quotes, notes, locators or ids. Proposer
names that are not plain labels print as `other`.

```bash
python3 quoth-proposal-audit.py "$QUOTH_HOME/ledger.db" [--days 30] [--now ISO] [--near 0.8]
```

For all time and for the last `--days` (by proposal time) it reports each proposal's outcome
(`accepted`, `accepted_edited`, `rejected`, `duplicate_rejected`, `superseded`, `expired`,
`pending`) and `rejection_share` (rejections / owner decisions, auto-accepts excluded),
broken down by origin, proposer, kind at proposal and at decision, `quote_verified`, presort
suggestion and who made it, mirror action (`memory:add`, `user:replace`, …: claims a release
up to 0.22 copied from Hermes's built-in memory), text length (the `600 (cap)` bin holds what
that copy truncated) and coarse text-shape flags (path, URL,
code, first person, …). It also gives time to decision, decision batch size, how rejections
were made (`applied_suggestion`, `direct`, `family_of_dropped_claim`), presort precision
and recall against the owner's final decision, proposals of a text or `subject_key` already
rejected, and how many rejected claims repeat an earlier rejected text (exact or with word
overlap ≥ `--near`). `health`'s 7-day counts are events, so a claim rejected, undone and
rejected again counts twice there; this audit counts claims.

## Commands

`quoth ledger [--ledger PATH] ACTION`; the ledger defaults to `$QUOTH_HOME/ledger.db`.
Claim records and reports print as JSON.

| Action | What it does |
|---|---|
| `propose --text T --kind K --origin O [--quote Q --locator hermes:S:M] [--subject-key K] [--supersedes ID] [--valid-from DATE] [--auto] [--confidence X] [--reason R] [--proposer P] [--state-db PATH]` | record a pending claim (an `owner_statement` quote is verified against `--state-db`, default `$HERMES_HOME/state.db`); `--valid-from` dates the fact, `--auto` adds it unreviewed (owner statements only: the CLI has no note snapshot) |
| `queue [--limit 20]` | oldest pending claims |
| `accept ID [--note N]`, `reject ID [--note N]` | decide one claim |
| `edit ID [--text T] [--kind K] [--note N]` | replace a claim with new wording (accepted) |
| `forget ID --reason R` | end an accepted claim's validity |
| `health [--max-pending 40] [--max-age-days 14] [--core-dir DIR] [--core-budget N]` | queue size, age and churn; with `--core-dir`, whether the published core is stale |
| `seed --file FILE` | import JSONL `{"text", "kind"?, "reason"?}` as pending `imported` claims |
| `nudge` | print one review reminder when claims wait, nothing otherwise (read-only) |
| `compile-core [--budget 6000] [--headroom 0.2] [--publish DIR]` | print, or publish, the core block |

`propose`, `accept`, `reject`, `edit` and `forget` publish the core again, at its budget, when one published in
`core/` beside the ledger no longer matches it. When that fails the decision stands: the reason is on stderr
(`core_publish_failed`), exit 1, and the next decision tries again. Run them with the sidecar's `TZ`: the days the
core shows are the days of the process that publishes it.

Exit codes: 0 ok, 1 runtime failure or a red health check, 2 usage error, 3 the ledger
refused the action (`{"error": code}` on stderr).

## Measuring knowledge updates

The public eval fixture seeds update chains (`eval/public/ledger-seed.jsonl`), and its
`knowledge_update` rows require the newest value to be served and no superseded value to be
injected (`stores.claims.hit@1`, `stale_leak`). Rows that ask what a value was before name
it with `follow: edits` (the value as it was, served as a past value). See [EVAL.md](EVAL.md).

The Hermes side (tools, routes, the review skill) is in [HERMES.md](HERMES.md).
