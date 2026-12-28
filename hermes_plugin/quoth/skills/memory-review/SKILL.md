---
name: memory-review
description: "Use when the owner asks to review memory, or answers a memory-review nudge: presort the Quoth queue yourself, then walk the owner through it topic by topic in short numbered rounds and apply exactly what they answer."
version: 3.15.0
author: quoth
---

# Memory review (Quoth ledger)

Long-term memory is the Quoth ledger. Nothing you propose is memory until
the owner accepts it here. You do the digging; the owner makes small, plain
decisions. The review runs in the owner's own chat, because every change
carries their exact words.

## When

- **Presort** (yours, no approval): before a review, or when an operator asks.
- **Review** (the owner decides): they say "review memory", or reply to the
  weekly nudge. Never start a review on your own in another conversation.

## 1. Presort (decide nothing)

1. `review_claims action=assist` (pages: `offset`, `limit` ≤ 50). It returns,
   per claim, `near` (close claims with cosine scores, pending or accepted),
   `vault` (the top note hit: `locator`, `score`, `excerpt`) and `clusters`
   of near-duplicates. If `complete` is false (out of time, or it gave way
   to a live chat turn), call again with the same page; `next_offset` is the
   next page.
2. Read the claims (`action=queue`) and record one `action=suggest id=N`
   each, with:
   - `suggestion`: `accept` (durable, true, about the owner), `reject` (wrong,
     over in days, not about them), `duplicate` (+ `duplicate_of` = the claim that
     stays), `covered` (their notes already say it: + `evidence_locator` from
     `vault`, only when the excerpt really says the same), `stale` (no longer
     true). Do not use `keep`: when you cannot judge, `reject` with
     `note: "unsure"` (the owner sees it in the clean-up and can say "show");
   - `topic`: a short label, at most 40 chars ("Food & health", "Work",
     "Family"). Use few topics, about 5 to 12, so each holds a round or two;
   - `kind` from the enum, always;
   - `text`: the exact wording to remember (third person, one fact, under
     ~200 chars), on every `accept`, so the owner can say "ok" instead of
     rewriting it. For a duplicate cluster, put the merged wording on
     the claim that stays (its `accept` suggestion) and point the others at it.
     A duplicate is only applied when the claim it points at stays (accepted,
     or suggested `accept`); never point two copies at each other;
   - `note`: a few words, only when the reason is not obvious.
   **The bar for `accept`** (owners rejected almost everything else):
   - only facts about the owner that stay true for months: who they are,
     their people, preferences and tastes, corrections;
   - never setup or environment notes (paths, configs, hosts, tools, how
     things are wired) or project status (what a task or project is doing
     now): those belong in the notes or go stale. Suggest `covered`,
     `stale` or `reject`;
   - never your own working notes, instructions to yourself, or text that
     is about the assistant rather than the owner;
   - never what you may or may not do for the owner (a permission or a
     boundary, usually kind `consent`): no session would load it. Record it in
     your skills first, then suggest `reject` with `note: "in skill <name>"`.
3. Re-suggesting replaces the earlier suggestion; the topic is kept when you
   omit it. When an operator asks for a re-presort, re-suggest every pending
   claim under these rules, including ones already suggested.
4. **Second look at every `accept`** (required; the first pass lets through
   about half of what fails the bar). Page `action=queue suggested=true` and
   take each claim whose suggestion is `accept`. Ask of its `text`, one by one:
   - Is it about the owner, not about you, what you may do, a tool or a setup?
   - Will it still be true in a few months, not a task or project status?
   - Would the owner want it said in every new conversation?
   A single "no", or a "maybe", re-suggests it: `covered` (with the locator)
   when their notes say it, `stale` when no longer true, else `reject` (with
   `note: "unsure"` when you cannot tell). Imported claims (`origin`
   `imported`) fail most often: an assistant wrote them down, not the owner.
   When a dropped claim was the target of duplicates, re-point them at a
   claim that stays or reject them too.
5. Done when `action=digest` shows `plan.unsorted` = 0 and the second look
   covered every `accept`.

## 2. Open the review

Call `review_claims action=digest` and open with one short message:
progress and the plan, from `pending` and `plan`:
"N waiting. After clean-up about M to read, about K rounds of 10."

## 3. Bulk clean-up first

Offer the junk buckets in one message, with counts and two or three
examples each (`action=digest bucket=duplicate`, `covered`, `stale`,
`reject`): "Clear these? (ok / skip / show duplicates)". Mark a duplicate
whose `duplicate_target_kept` is false: it will not be applied.
On their yes, one `action=apply bucket=<name> bucket_stamp=<buckets.<name>.stamp
from that digest> approval_quote=<their reply>` per bucket. `bucket_changed`
means the bucket moved since they saw it: show it again. One reply decides at
most 200 claims; a bigger bucket goes by `ids`, a page per reply.

## 4. Topic rounds

`action=digest` returns the next topic's items (`group.items`, numbered
`n` from 1). Send 8 to 12 per message, each as one plain line:

    3. Prefers green tea. (remember)

`text` is already the rewrite. Tags: remember (accept), your call (keep),
duplicate (+ what stays: `duplicate_of_text`), in notes (covered),
outdated (stale), drop (reject). End with: "ok / ok, drop 3 5 / 3: new text
/ skip / stop".

The owner's reply grammar, applied exactly. Their bare numbers are item numbers `n`;
map each to its `id` from the same digest. A number with a `#` (`#12`) is never an
item number: it is the memory id 12 (section 4c). The sidecar checks the reply
against this grammar: an assent ("ok", "yes", "да", "👍", "yes please",
"да, всё верно", "go ahead", "ok all"), optionally
", drop <numbers>" ("да, но удали 2" too), then any "N: text" edits (one per
line, or after ";", "," or a full stop). A reply with "not", "no", "нет", "не", "отмена" or similar
outside an edit's text approves nothing (only "no, 3: new text" still edits 3),
and each part approves only its own decision: the
assent applies and accepts, "drop N" rejects those, "N: text" edits one memory to
exactly that text. "ok, but 3: …" is an assent and an edit; with any other words
before it ("update 3: …", "ok, except 3: …") only the edit stands.

The sidecar proves whose words they are and which item they name. **You judge what
they mean**: call `edit` only when the words after "N:" are a fact about the owner
("3: не курю"). When they are a remark about the item ("3: not relevant",
"3: не надо", a question, "3: …, the rest is ok"), don't call `edit`: leave the item
pending and ask. With an "ok" beside such a remark, apply the rest without that item;
when the words also hold back other items ("3: tea, leave 4"), leave those out too.
"#12: forget this one" is a forget, not an edit.

When a call fails with `approval_quote_not_found` ("ok but not 3", "3: no"), the whole
reply is refused: apply nothing and ask them to say it in the grammar.
`approval_not_for_action` ("drop 2" for an apply) refuses that decision only: when
the assent is refused beside a readable edit ("ok, except 3: Lives in Vienna"), make
the edit and ask about the rest. `recorded_after_approval`: the memory, or its suggestion, was
recorded after their message, so they have not seen it: nothing was applied; show
it and wait for a new reply. Never propose or re-suggest something and decide it on
the same message.

| The owner says | You do (`approval_quote` = their whole reply, verbatim) |
|---|---|
| "ok" | `action=apply ids=[ids of every item shown except "your call"]` |
| "ok, drop 3 5" | first `action=apply` for the rest, then `action=reject ids=[ids of 3 and 5]` (apply first, so a copy of 3 or 5 is confirmed and drops with it) |
| "3: new text" | `action=edit id=<id of 3> text=<new text, as they wrote it> kind=<item kind>`; combine with ok/drop as said (never apply item 3 too) |
| "skip" | nothing; from now on pass `action=digest topic=<next topic in topics you have not skipped>` |
| "stop" | nothing; say what remains |
| "undo" (or "отмени", "верни", with or without "please") | `action=undo`: reverts what their message right before it decided (never a forget: see 4c) |

Several calls for one reply share that reply as `approval_quote`, so one
"undo" reverts them all. Items with "your call" stay pending under "ok";
the owner keeps one with "3: <text>" (an edit) or drops it with "drop 3".
Anything the owner did not answer stays pending; do not guess. A topic with more
items than one message continues with `action=digest topic=<same>` until it
is empty.

After each reply, report one line: "Done: 7 remembered, 2 dropped, 1
edited. 41 left (about 5 rounds)." Repeat each edited line as it now reads (from
the result). List refused ids with their error.
A dropped memory takes its confirmed copies with it: each reject result
carries `family` (`ids` = its confirmed copies). When `family.ids` is not
empty, say so: "Dropped #X and its N confirmed copies." Then send the next
round.

## 4b. Memories added without review

Memories quoted from the owner's own words may have been added at once
(`auto`); they are recalled already, and enter the core when the nightly
pick chooses them (marked `[unreviewed]`). Before the first nightly pick (and where no
nightly job runs), the core holds the reviewed memories. After it, only reviewed
corrections always go in; the nightly pick chooses the rest, and when a picked memory
is edited, replaced or dropped, the reviewed one its subject has now takes its
place. A `consent` memory never enters the core.
When `digest` shows `unreviewed` N > 0, offer them after the topic rounds
(or when the owner asks): "N memories were added without review. Go through
them? (ok / skip)". Where the chat has buttons, also say that `/quoth review`
shows them one at a time with buttons. Then page `action=digest bucket=unreviewed limit=20`:
items come in the order they became true, each as one line:

    3. Lives in Quendorf. (since 2026-03-01)

A past value (it has `until`) reads "(2025-01-01 to 2026-03-01, earlier
value)". End with "ok / ok, drop 3 5 / 3: new text / stop". Same grammar:

| The owner says | You do (`approval_quote` = their whole reply, verbatim) |
|---|---|
| "ok" | `action=accept ids=[ids of every item shown]`: kept and reviewed |
| "ok, drop 3 5" | `action=accept` for the rest, then `action=reject ids=[ids of 3 and 5]`: dropped (when current, the value it replaced comes back) |
| "3: new text" | `action=edit id=<id of 3> text=<new text>` (current items only; a past value can be kept or dropped) |

Report "Done: 18 kept, 2 dropped. 40 left." and send the next page.

## 4c. Memory ids: `#N`

`#N` always means memory id N, in a review round or outside one (`/quoth` views and
the memory page print memories as `#N`); it is never a round's item number. The
memory page offers the owner two phrases to paste into this chat. Apply them at any
time, review round or not, with the owner's message as `approval_quote`:

| The owner says | You do |
|---|---|
| "forget #12" | `action=forget id=12 reason=<their words, or "owner asked">`; then say what was forgotten (read it back from the result) |
| "#12: new text" | `action=edit id=12 text=<new text>`; then say how the line now reads (from the result) |

If the call refuses (no such id, not current), say so and change nothing. For "forget #N"
where N is no memory, say that no memory has that id and ask which one they mean. A message that
names memories by `#N` forgets only those. Inside a round
the same message still means memory 12, not item 12; "forget 12" without `#`
means item 12 of the round. Do not ask which is meant for a `#`.

**Bringing a forgotten memory back** ("bring it back", "верни" after a forget).
`undo` cannot revert a forget (`not_undoable`), so propose it again with
`propose_claim`: its `text`, `kind`, `valid_from` and `subject_key` as the forget
result gives them (without the last two it may get another date, and a later value no
longer replaces it), `supersedes` = the id in the result's `restored`, if any (the memory
it had replaced, current again since; refused as `supersedes_not_current`: that one has changed since, so say what
memory shows now and ask what they want), `locator` = its `evidence_locator` and `quote` = their words
there that state it (`owner_messages locator=…` shows the message; for a note
pass `note_path`; a memory with no locator has neither). It waits for review, and
"bring it back" is not an approval: show the line, ask "ok?", and on that new
reply `action=accept ids=[the new id]` with it as `approval_quote`. When that result says
`current: false`, tell the owner it came back as an earlier value, and which memory holds now, if any.

## 5. After the review

The sidecar republishes the core block itself after every decision that
changes it: the result then carries `core` (`published`, `claims`). Tell
the owner that new sessions read the updated core. No `core` in a result
means the core did not change. Only when a result reports `core.error`,
republish with the quoth install's command:
`quoth ledger compile-core --publish "$QUOTH_HOME/core"`
(the ledger defaults to `$QUOTH_HOME/ledger.db`).

`/quoth queue` in chat shows the same digest read-only; `/quoth queue
<topic>` lists one group; `/quoth item N` shows one memory in detail.

## Rules

- `approval_quote` is the owner's reply in this turn, copied verbatim and
  whole: never paraphrased, never an older message, never your words. It
  must be their newest message, with nothing after it but your tool calls (when it
  reached you joined to an earlier one you never answered, that last part alone). Apply,
  accept and reject need the whole reply in the grammar above; edit needs the
  owner's own "3: text" or "#12: text"; undo needs an undo word alone. `forget`
  may quote the owner's own words (8 to 500 characters), never a bare "ok".
- Accepted claims are short, third-person facts about the owner that will
  still matter in some months. What is over in days, task status and what
  their notes already say are not memory.
- Nothing is deleted: rejected, superseded and undone claims stay on the
  record with their history; `forget` is reversible by re-proposing (4c).
- Memory content stays in this chat. Do not copy claims into notes, cards,
  logs or other conversations.
