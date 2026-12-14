# Conversation module

Stores chat threads: a `conversation` per thread, its `message` rows, the `execution` each
user turn produced, and the `conversation_event` log a stream replays from. It implements
PRD E3–E5.

- **Module:** `src/agento/modules/conversation/`
- **Depends on:** `agent_view` (`sequence: ["agent_view"]`), so `module:disable agent_view`
  disables this module too.
- **Disabling it** takes chat away and nothing else: the queue, the channels and every other
  module run unchanged, because no framework code imports this module.

See [docs/architecture/conversations.md](../architecture/conversations.md) for the model,
the four identifiers and the event contract. This page is the module's operational detail.

## Tables

| Table | Holds |
| --- | --- |
| `conversation` | One thread: its owner, its agent_view, `active` or `archived`, `pinned_at` (NULL = not pinned), and `thread_id` — the framework thread it shows, one conversation per thread (migration 007). |
| `message` | One turn. `uploads` (migration 010) holds the attachment descriptor a submission claimed, or NULL. A `user` row carries its poster (`author_user_id`, migration 009: the job is published as that user, never as the owner) and the job bookkeeping (`job_id`, `execution_id`, `job_state`); a CHECK keeps that off an `assistant` row. |
| `execution` | One attempt at answering a turn. `execution_id` is unique; `(job_id, attempt)` is **not** — the pool-wait path refunds an attempt, so two real attempts can carry one number. The mint writes the attempt's harness, provider, model and `credential_id` (an id; the label is read through a join), and `tool_risk`, the run's lethal-trifecta assessment (`framework/tool_risk.py`, `"direct": "recorded"`, `uncovered` empty: a run with a direct MCP server does not start; an old row can hold `"pending"` or names). |
| `conversation_event` | The append-only log a stream replays. Its `id` is the cursor, and it is global, not per-thread. `UNIQUE (source_kind, source_id)` makes the relay idempotent. |
| `execution_delta` | Per-execution streamed output, bounded by the `stream/max_delta*` limits. |
| `conversation_prune_watermark` | How far retention has pruned each thread. |

`message.job_id` and `execution.job_id` deliberately have **no** foreign key: jobs are pruned
on their own schedule and a message must outlive its job.

## Config

Every numeric field declares `min`/`max` in `system.json`, which is enforced on all three
config levels — see [the config README](../config/README.md#numeric-bounds-min-max).

| Path | Default | Range |
| --- | --- | --- |
| `conversation/claim/defer_backoff_ms` | 1000 | 250 – 30000 |
| `conversation/stream/poll_interval_ms` | 500 | 100 – |
| `conversation/stream/max_per_user` | 4 | 1 – 16 |
| `conversation/stream/heartbeat_seconds` | 15 | 1 – |
| `conversation/stream/max_duration_seconds` | 900 | 1 – |
| `conversation/stream/max_deltas_per_execution` | 2000 | 1 – 20000 |
| `conversation/stream/max_delta_bytes_per_execution` | 1048576 | 1024 – 8388608 |
| `conversation/stream/max_fragment_bytes` | 8192 | 256 – 65536 |
| `conversation/history/page_size` | 100 | 1 – 500 |
| `conversation/sweep/pending_grace_seconds` | 60 | 5 – 3600 |
| `conversation/limits/max_message_bytes` | 32768 | 1024 – 49152 |
| `conversation/limits/uploads_per_message` | 10 | 1 – 20 |
| `conversation/limits/upload_retention_hours` | 24 | 1 – 168 |
| `conversation/retention/event_days` | 0 (for ever) | 0 – |
| `conversation/retention/outbox_days` | 7 | 1 – |
| `conversation/retention/archived_days` | 0 (for ever) | 0 – |
| `conversation/retention/idle_days` | 90 | 7 – |

Each retention field reads a different clock: `event_days` and `outbox_days` from the row's
`created_at`, `archived_days` from `conversation.updated_at`, and `idle_days` from the newest
message's `created_at` (a channel thread: its `last_activity_at`). All four comparisons are
strict. `0` in `event_days` or `archived_days` keeps the rows for ever (the default).
`stream/max_fragment_bytes` cuts each string field of one live fragment (its text, a
tool's input or output) before the per-run byte cap counts it.

## REST

| Method | Path | Answers |
| --- | --- | --- |
| POST | `/api/conversation/threads` | `201 {id}` |
| GET | `/api/conversation/threads` | the caller's active threads and the channel threads linked to the caller, each with `owned`; `?scope=channels[&channel=<source>][&before=<cursor>]` lists the channel threads instead (admins only, a non-admin gets `[]`), newest activity first, each row with a `cursor` for the next page; `?scope=shared[&before=<thread id>]` lists the threads a channel shares with the caller, `{conversations, next}` ([conversation-access.md](../architecture/conversation-access.md#the-shared-list)) |
| GET | `/api/conversation/threads/{id}` | one thread, with `live`, `run_details` and its newest 50 `runs` (harness, provider, credential label, model, tokens, job id, and a sub-agent's `parent_job_id`, `depth`, `resume_job_id` and `agent_view` only with `run_details`; the `run.started` event carries `parent_job_id` and `depth` for every reader, and `resume_job_id` and `agent_view` only with `run_details`), each run's `tool_risk` for an **admin** only (never for a `run_details` grant, never in a message or an event; `null` for a run from before it; the panel shows a top-level run whose risk equals the previous assessed run's as a compact red alert, "Same risk as the last assessment.", with the tools behind **Show tools**), each run's `requester` for every reader (the linked user's username for a job of the conversation's own view; else, and for a sub-agent run of another view, the channel's display name; else null), and its newest 50 sub-agent `jobs` (`id`, `parent_job_id`, `depth`, `status`, for every reader: the rail's tree) |
| GET | `/api/conversation/threads/{id}/timeline` | `?before=<event id>&before_at=<its created_at>&limit=<n>`: one page of events in time order `(created_at, id)`, oldest first, `{events, has_older, newest_id}`. On the newest page `newest_id` is the conversation's highest event id, the stream's cursor. A cursor at or below the prune watermark is `409 cursor_expired`; a bad `before_at` is `400`. A bare `before` (no `before_at`, deprecated, see ROADMAP.md) reads its event's time, and is `409 cursor_expired` when that event is gone |
| PATCH | `/api/conversation/threads/{id}` | `{title?, pinned?}`: renames the thread, pins or unpins it — the refreshed thread; `400` on an empty body, a title past 255 characters or a non-boolean `pinned`, `404` on a thread this caller cannot see, `403` on a channel thread the caller does not own, `409` past `MAX_PINNED` (50) pinned threads |
| DELETE | `/api/conversation/threads/{id}` | archives it (§10.1's deletion is an operator path); `403` on a channel thread for a caller who is neither its owner nor an admin |
| GET | `/api/conversation/threads/{id}/messages` | its messages; each has `author`, the username of who posted it (null for an assistant row or a gone user) |
| GET | `/api/conversation/jobs/{id}` | `{id}`, the conversation of that job's thread, when the caller may read it; otherwise 404 (the job Details drawer's **Open conversation**, [panel.md](../architecture/panel.md#module-screens)) |
| POST | `/api/conversation/threads/{id}/messages` | `201` on the first submission, `200` on a repeat; in a **channel** thread it posts an operator reply — `403` without `conversation.channel_write`, `409 read_only` when the thread has no `external_ref` |
| POST | `/api/conversation/threads/{id}/regenerate` | `{message_id, client_message_id}`: asks that user message again as a new turn — `201`, `200` on a repeat of the same `client_message_id`, `404` when the id is not a user message of this thread |

### The owner list, pins and search

The owner list is one page (`history/page_size`) with no pagination, ordered pinned-first
(`pinned_at IS NULL`, then `pinned_at DESC`, then activity). It also holds the channel threads
whose jobs are linked to the caller ([a linked requester](../architecture/conversation-access.md#a-linked-requester)),
with `owned: false` and sorted by activity only (never pinned). Pinned-first over one LIMIT could
hide every new thread, so two bounds hold it open: a user may pin at most `MAX_PINNED` (50)
threads, and the query asks for `page_size + MAX_PINNED` rows — a full set of pins still leaves a
whole page of unpinned ones. The cap is an aggregate, so `set_pinned` counts and writes under one
per-user lock (`SELECT id FROM user … FOR UPDATE`); lock order is the user row, then the
conversation row (SCL-1). Search is in the browser over the loaded page — not a route.

The PRD writes these under `/api/conversations`. A module owns `/api/<its own module name>/`
and nothing else ([panel.md](../architecture/panel.md#module-routes)), so a module named
`conversation` cannot own `/api/conversations`, and the prefix's trailing `/` is why the
collection needs a `threads` segment under it. The rule wins over the spelling
([DECISIONS.md](../../DECISIONS.md)).

A `POST` into an **archived** thread is not refused: it reactivates the thread first and
dispatches `conversation_reactivate_after`, then submits. The body is validated before the
reactivation, so a rejected post never revives a thread it failed to land in.

Every route is session-authenticated, CSRF-checked and rate-limited by `web`'s one dispatch
path — a manifest cannot opt out of any of them.

### One reach gate

`service.load_visible()` is the single place a read resolves a thread. It returns the row
only when the caller owns it (or is `admin`, or the thread's channel grants the read through the
[access seam](../architecture/conversation-access.md), or a job of the thread is
[linked to the caller](../architecture/conversation-access.md#a-linked-requester)), **and** `can_reach()` covers its
`agent_view_id`, **and** `scope_is_active()` says that scope is still live. Otherwise it
returns `None`, which every route renders as **404, never 403** — a 403 would confirm the
thread exists. Reach is therefore re-evaluated on every request: deactivating the view, or
removing the role's grant, hides the thread from the next one.

### Run details (ACL resource)

The module declares the ACL resource `conversation.run_details` in `di.json`. It covers the trigger
prompt, tool input and output, the error text, and a run's harness, provider, credential label,
model, tokens and job id. `admin` has it built in; a
`user` gets it only by a grant on the thread's workspace or view
(`bin/agento grant:add --role user --operation conversation.run_details --workspace <code>`).
Tool names, statuses and the fact of an error stay visible to everyone who reads the thread.

### Turns and sub-agents in the panel

**Languages.** The screen texts are in `conversation/i18n/en.json` and `pl.json`, namespace
`conversation`: the screen keys, `error.<CODE>` for each refusal code, the menu entry
`nav./conversations` and the job link `joblink`. A staging refusal that `framework/uploads.py`
makes (`UPLOAD_TOO_LARGE`, …) has its text in `panel` ([i18n.md](../development/i18n.md)).

A conversation is one thread, and each job of the thread is one turn: a Jira issue that had
seven rounds shows seven turns. A run with `depth > 0` (a sub-agent job) is not a turn. It is a
collapsed card inside its parent's turn — "Sub-agent #id · view · harness · resumes #id" and
its state — that opens to the child's own items and answer. The card sits after the
`agent_run` call that returned its job id; without `run_details` the tool output is not sent,
so it goes to the end of the parent's run. The view, the resumed job and the harness are run
details and are left out without the grant. A child whose parent run is not loaded (an older
page) stays at the top level as "Sub-agent #id of #parent". A run is known as a sub-agent's
only from its `run.started` event: when that event is on an older page that is not loaded (or
was trimmed from the timeline), the run shows as a plain turn until "Load older" brings it back.
In a channel thread such a turn starts with "The beginning of this run is not loaded" (or "…is
not available" when no older page is left), never with a trigger header. The trigger shows when
the channel asked (`queued_at`), on its own time line unless the line above shows the same
minute, and "N earlier attempts are not shown" when a retried job has more runs loaded.
"Load older" adds the page above what is on screen and does not move the view (when the first
new item is below the fold, it scrolls to it); it does not jump to the bottom, and following
stops when the timeline becomes scrollable. A failed page shows its error in the thread view and
in a job view.
In a channel thread, a follow-up turn
(`schedule_followup`, or a sub-agent's wake) is labelled "Follow-up", with "resumes #id" when
it continues a session.

A running conversation keeps a pulsing green dot on its row, visible without hover. The rail
itself is dragged by the grip on its right border (220-480 px, arrow keys too) and the width is
kept in the browser (`agento-rail-width` in local storage).

The rail shows the same nesting as a tree under the open conversation: one row per sub-agent
job, under its parent job's row, built from the thread's `jobs` (a queued job has a row too).
Between the chevron and the name a dot shows the job's status in the Jobs page tones (TODO
gray, SUCCESS green, FAILED and DEAD red), and a running job's dot pulses green. A click on a job row opens
`/conversations/<id>?job=<job id>`: the main panel shows only that job's run (its task with
`run_details`, its items, its own sub-agents as cards), read-only, with a link back. A click on
the open conversation or the open job folds or unfolds its rows. A child whose parent is not in
the newest 50 jobs hangs from the conversation. A job whose events are on an older page says
"This run is not loaded" until "Load older" brings them.

### Channel write (ACL resource)

A **channel** thread mirrors a Jira issue or a mailbox, so a post into it speaks to whoever is on
the other side. The module declares `conversation.channel_write` for exactly that.

**Today this means an admin**, except for a conversation whose channel shares it (below). Reading
a channel thread is otherwise an admin's only (D-E9-3), and a route refuses what the reader
cannot see with 404 before it ever consults the grant — so a `user` with
`conversation.channel_write` still gets 404 on such a thread. Once reads open to a role (ROADMAP
E9), the grant is the gate:
`bin/agento grant:add --role user --operation conversation.channel_write --workspace <code>`.
The reply is published by `complete_pending` as a **`followup` job on the thread's own source and
`external_ref`**, in the channel's own thread (`conversation.thread_id`), with the operator's text as the job's `context` — so it continues the external
task instead of starting a panel conversation. Everything else is the panel path unchanged: the
message row and its `message.created` event commit first, the publish follows, and `sweep_pending`
recovers a crash between them through the same one publisher.

A channel may also grant the write for its own conversations (`conversation_access(..., "write")`,
[conversation-access.md](../architecture/conversation-access.md)): a schedule's owner and the users
it is shared with post into its conversation without the grant.

`GET /api/conversation/threads/{id}` carries `channel_write` on a channel thread, so the panel
hides a composer the reader could not use; the route checks the grant regardless.

### Regenerate

`POST …/regenerate` re-asks an existing user message as a **new** turn. The caller names the
message — "the newest one" stops being a stable identity as soon as a regeneration lands beside it
— and supplies the `client_message_id`, so the existing `uq_conversation_client_message` makes a
repeated click a replay and a second, deliberate regeneration a second turn. Ordering is the
claim-time rule (§4.4): nothing new serialises here.

### Title

A thread created with no title takes one from its first message: whitespace collapsed, cut on a
word boundary at 60 characters with `…`. It is set in the submit transaction
(`UPDATE … WHERE title IS NULL`), so a thread created with a title keeps it and an old untitled
thread takes the title of its next message.

`scope_is_active()` is a **new** framework predicate beside `can_reach()`, never folded into
it: E2's admin screens call `can_reach()`/`visible_agent_views()` precisely in order to
administer a deactivated view, and an active check inside them would make such a view
unreactivatable.

A thread whose `agent_view_id` is NULL lost its view to a **delete** (`ON DELETE SET NULL`).
There is no scope left to reach or to deactivate, so it stays readable to its owner — and a
new turn on it answers 404, because there is nothing left to run it.

## Files on a message

A composer file goes through **two trees**, and nothing is ever moved between them. Staging is
the framework's (`framework/uploads.py`): the conversation module is the owner `t<conversation>`
of its files, as the scheduler is the owner `s<schedule>` of its own
([scheduler.md](scheduler.md#files-on-a-schedule)). The size cap of one file is
`core/uploads/max_bytes` (default 26214400, range 1024 – 26214400), for every owner:

| | Staging | Delivered |
| --- | --- | --- |
| Where | `workspace/uploads/t<conversation>/u<user>/<upload_id>/<name>` | `<thread shared>/attachments/<key>/<name>` |
| Owner | `agent`, dirs 0700, files 0600 | the preparer's uid + `THREAD_GID`, dir 2750, files 0640 |
| Written by | `POST /api/conversation/threads/<id>/uploads` | run preparation (`deliver_attachments`) |
| Emptied by | the sweep, after `limits/upload_retention_hours` | thread retention |

The upload route stages one file and answers `{upload_id, name, bytes}`. The id is **not** a
right: it is only usable by the user who staged it, in the thread they staged it in, because
the directory it is looked up in is addressed by both.

A submission names its ids in `upload_ids`. The claim is a pure DB write — the descriptor
`{"key": "m<message_id>", "files": [{"from": …, "as": …}]}` is written to `message.uploads`
inside the insert's own transaction, under the conversation's named lock `cv_up:<id>`, which
the sweep also takes. Nothing is copied or renamed at submit time, so there is no filesystem
step that can fail half way inside a transaction. A file the caller may not use refuses the
whole message: a submission is its files, or it is nothing.

`complete_pending` reads that column and passes the descriptor to the job as
`job.attachments` — a vendor-free column the framework reads without asking any module what it
means (MOD-1). The published prompt is the user's text only. When the job runs, the framework
(`Workflow.execute`) appends

```
Attached files:
- ./shared/attachments/<key>/<name>
```

for that turn ([threads.md](../architecture/threads.md)). A history rebuilt for a fresh session
keeps the same lines for each EARLIER turn that carried files (`workflow.turn_text`, through the
framework's `attachment_block`). A message that carries only files needs no text, and is titled
by its first file.

Run preparation copies each file into the thread's `shared/attachments/<key>/` **after** the
`./shared` link exists, into a temporary sibling that is renamed into place. Every step runs
against an open directory fd, never a path string: `shared/` is writable by every run of the
thread, so an earlier turn can plant `attachments` or `<key>` as a symlink — and can replace
it *after* a path-based check and before the copy. The inode that is checked is the inode
that is written, chowned and renamed (SEC-5). A job with no thread gets the same tree under
its own run dir's `shared/`.

A delivered directory counts as done only when it holds **every** name; then its sources are
never read — which is what makes a retry work, and what lets `regenerate` reuse the files
verbatim (`key` included) long after staging is swept. A regeneration takes no `upload_ids`:
the two are alternatives, not a merge.

That complete directory is also what releases the staged sources. The sweep asks the thread,
never the job: a run can reach a terminal state by failing *during* preparation, before the
copy, and a Retry would then find the only copy gone. A confirmed delivery releases its
sources at the next tick; anything else waits for `limits/upload_retention_hours`.

## Submission: two commits, never one

`POST …/messages` follows §4.1 in three steps: insert the message `pending` and **commit**,
publish the job, then record `job_id` and `published`. One transaction around the insert and
the publish would either announce a job that rolled back or lose a job a message is waiting
on. The cost is a `pending` row after a crash, and the idempotency key is derived from the
message id, so finishing it later re-publishes into the **same** job.

`client_message_id` is unique per thread: a repeat is answered `200` with the same
`message_id`/`job_id`, and only the winning insert writes the `message.created` event — a
replay must not announce one turn twice. `conversation_message_after` follows the same rule:
it is dispatched by the call that publishes the job (the submission, or the sweep finishing a
`pending` message), so a replay announces nothing.

Every text a request body carries — `title`, `client_message_id`, `content` — is checked for
**UTF-8 encodability** at the gate. JSON can carry a lone surrogate (`"\ud800"`) that UTF-8
cannot encode; refused at the gate it is a `400` the caller can act on, while carried past it
the first encode (the column, an SSE frame, a log line) would raise and hand the caller a `500`
for an input that was theirs to fix.

## The run: channel, workflow, and where the prompt stops

The module declares the job type `conversation`, a channel of the same name, and
`ConversationWorkflow`. `job.reference_id` is `"<conversation id>:<message id>"` — written in
the job insert itself, so a claim never reads it half-written — and an unusable one fails
closed with an error that names what it got and what it expected.

The prompt is built from the thread's messages **up to and including that message id**, never
from "every message of the conversation". While turn 1 waits to be claimed the user may
already have queued turn 2: §4.4 defers turn 2's *job*, but nothing would stop turn 1's
*prompt* from swallowing it. The thread would then answer a question the user was never told
had arrived, and turn 2's own job would ask it again.

The channel's own fragments are deliberately short: the task arrived over the panel, the
whole context is the thread, and a channel inventing instructions here would be putting words
in the user's turn.

## The sweep

`conversation:sweep` (cron, every minute) runs both halves of §4.4's backstop:

1. `sweep_pending` finishes every `pending` message older than
   `conversation/sweep/pending_grace_seconds`;
2. `reconcile_terminal` advances a `published` message whose job is already `SUCCESS`,
   `FAILED` or `DEAD`. `TODO`, `RUNNING` and `PAUSED` are left alone: a retry and a stale
   recovery both pass back through `TODO` with the execution finished, and advancing there
   would let the next turn run beside the retry. `PAUSED` is §4.5's case.

Without the second half, a crash between a job's terminal commit and §5.3's finalizer write
strands a message at `published` — and §4.4 reads exactly that column to decide whether the
next turn may run, so the thread would be blocked for ever.

## Hot-reload caveat

`config:set` and `mo:en`/`mo:di` apply live, because the consumer re-runs `bootstrap()` when
idle. Editing this module's **Python** source still needs a container restart
(`docker compose -f docker-compose.dev.yml restart cron`) — `sys.modules` caches it.

## One turn at a time

A thread answers its turns in order. The rule is this module's; the seam is the framework's
`job_claim_before` (see [../architecture/events.md](../architecture/events.md)).
`ConversationOrderingObserver` runs inside the claim transaction: if the thread has an earlier
turn whose `job_state` is still `pending` or `published`, it sets the verdict to `DEFER` and asks
for `conversation/claim/defer_backoff_ms`. The job stays `TODO`, its attempt count untouched, and
the queue offers it again after the backoff.

Three properties follow, and each has a test:

- **The framework names no conversation.** The delay travels in the event; `grep -rn 'conversation/'
  src/agento/framework/` finds nothing. Disable the module and there is no rule (MOD-2).
- **The block is per thread, not per queue.** Another conversation, and every non-conversation job,
  is claimed while one thread waits.
- **A `reference_id` this module cannot read is not an ordering question.** It is claimed and left to
  the workflow, which fails it into the normal retry/dead path — deferring it would hold it forever,
  invisibly.

The refusals are collapsed into a stretch, so a thread blocked for a minute produces one
`job_defer_after` and one `job.deferred` outbox row when the block ends, not sixty.

## The execution seams

The framework owns the job; this module owns the *execution* — the row that says which
attempt produced which output. They meet at the four protocols in
`framework/execution_hooks.py`, declared in this module's `di.json` under `execution_hooks`
and loaded by `bootstrap()`. At most one module may implement each, and `module:validate`
refuses a second before `setup:upgrade` applies a single schema change.

| Seam | Implemented by | With none registered |
| --- | --- | --- |
| `execution_id_provider` | `ConversationExecutionIds` (records the `RunProfile`: harness, provider, model, credential id, tool risk; also the optional `record_tool_risk`, which the consumer finds with `getattr`, so a mint-only provider still registers) | the execution id is `None` |
| `execution_finalizer` | `ConversationFinalizer` | no finalize write; the transition is today's |
| `resume_session_resolver` | none (deprecated: a turn continues the session of its thread's line, `framework/threads.py`) | the session comes from the thread line only |
| `execution_delta_sink` | `ConversationDeltaSink` | deltas are discarded |

A follow-up turn resumes the previous turn's session and is sent the new turn alone. Before
that, the workflow asks the runner's optional `prepare_resume`, which moves the session into
the new run dir; when the session is gone, the turn runs fresh with the whole thread instead
of failing every later turn (see [harness contract](../architecture/harness-contract.md)).
A session belongs to the harness that made it: when the previous turn ran on another harness
(the view's harness changed, or the job was pinned with `job:set-runtime`), nothing is resumed
and the turn runs fresh with the whole thread from the database.

The provider mints a **UUID**, not `{job_id}-{attempt}`: the pool-wait path refunds an
attempt, so two real attempts of one job can carry one number and an id built from the pair
would collide on `execution.uq_execution_id`. It writes the row on the framework's open
connection and does **not** commit — the row commits with the transition that produced it,
and rolls back with it.

The finalizer is called from every transition that ends an *attempt*, not only from the ones
that end the job: a retried attempt closes its execution while its job goes back to `TODO`.
On the recovery paths the framework never held the other process's id, so it passes
`execution_id=None` and the finalizer resolves the row by `(job_id, attempt)`.

`job.failed` is the one row of this flow the **framework** writes, in the same transaction as
the failure: it is a framework job transition, and a module that owned it would make the
module-disabled guarantee silently exclude the event a waiting reader most needs. Its payload
is `job_id`, `attempt`, `execution_id` and a closed four-value `kind`
(`timeout | harness_error | credential_error | internal`) — never exception text, never agent
output.

## The outbox relay

The framework records its own job transitions (`job.queued`, `job.claimed`, `job.deferred`,
`job.failed`) into `job_event_outbox`, in the same transaction as the transition. That table
is framework-owned and names no module (PLC-2). `conversation:relay` — one cron entry, one
process — turns the rows that belong to a thread into `conversation_event` rows.

Cron starts it every minute, and one invocation runs a pass (up to 500 outbox rows and 500
tool calls) every second for 55 s, so an event lands about 1 s after its transition. The
invocation holds the MySQL named lock `conversation_relay` for its whole run: when two
invocations overlap, the second one exits at once with no pass. It prunes relayed rows
once, at the end.

**The classification order is the contract.** A row is classified by `job.source` first,
never by its reference value:

| The outbox row's job | Outcome |
|---|---|
| gone (jobs are pruned on their own schedule) | terminally relayed, `WARN`, no event |
| `source != 'conversation'` | relayed, no event, whatever its `reference_id` |
| `source = 'conversation'`, resolvable `reference_id` | one event |
| `source = 'conversation'`, unresolvable | terminally relayed, `WARN` |

Nothing is left pending. The resolution reads `message.id`, taken from `reference_id` —
**never** `message.job_id`: §4.1 inserts the job in one transaction and sets `message.job_id`
in the next, so a relay tick between the two would mark `job.queued` relayed with no event
and lose the first event of every thread. The conversation is then read off the message row,
not off the reference's prefix.

Ordering is by outbox `id`, which is why there is exactly one relay and deliberately no
inline post-commit relay beside it: two relays interleave and invert the order that
`conversation_event.id` is supposed to give a thread. Idempotency is
`UNIQUE (source_kind='outbox', source_id)`, so a re-run inserts nothing twice.

With the module disabled the framework still writes its rows — it does not branch on module
state — and they are simply never relayed; `core/outbox/retention_days` is the backstop that
bounds them. `conversation/retention/outbox_days` is the module's own, faster cleanup over
**relayed** rows only: deleting an unrelayed row would lose its event.

### `tool.called`

A tool call is audited by the toolbox, in Node, which knows nothing about conversations.
`conversation:relay` projects those rows in the same tick as the outbox.

`tool_invocation.execution_id` is **not** the run's execution id — the dispatcher mints a
fresh UUID per call and that column is `UNIQUE`. Migration `047` adds `run_execution_id`,
which the dispatcher copies off the auth context, and the projection joins through
`execution` to reach the job. Joining through `toolbox_capability` instead is not an option:
capability rows are purged and the audit outlives them.

The checkpoint is `tool_invocation.conversation_relayed_at`, on the **producer** row. Read
off the event table instead, §10.1's prune would resurrect every `tool.called` it had just
deleted. A call still `pending` is left for the next tick rather than projected with a guess
at its outcome — the dispatcher finalizes every exit.

The payload carries the tool name, the scope, the execution id, the `tool_invocation` id and
the outcome, and **no raw argument or result**: the audit itself only ever held a digest of
the arguments, and an event is one hop closer to a browser than the audit is.

Ordering is bounded on purpose: `tool.called` comes from outside the outbox sequence, so a
tool event may land beside a lifecycle event rather than strictly between two of them. A
reader may assume no more than "after that execution started".

## The finalizer

`execution` and `message` are module tables, and §6.4.1 requires the framework to keep
working with this module disabled, so the framework may not write them. It calls
`ConversationFinalizer` instead — §5.3's `execution_finalizer` seam — on its **own open
connection**, inside the transaction that ends the attempt. Either the transition and these
rows are both there or neither is.

Per call it writes `execution.status` from the outcome **always** (a retried attempt closes
its execution while its job returns to `TODO`; a finalizer bound to the terminal status
alone would leave those rows `running` for ever), and `message.job_state = 'terminal'`
**only** when `job_terminal` — §3.2's rule expressed as an argument rather than as a list of
call sites. It does **not** write `job.failed`: that is a framework job transition, and a
module that owned it would quietly drop it from the module-disabled guarantee.

When the run produced an answer it also writes the assistant `message` row and the
`assistant.message` outbox event. **The event is written only when the insert actually
won.** The two writes have different uniqueness — the message row is pinned by
`(conversation_id, execution_id)`, while every outbox row is a fresh id — so writing the
event unconditionally beside the insert would let a replayed terminal transaction re-use the
one message row and still emit a second event, and the relay, faithful by design, would
deliver the same answer to the thread twice.

When `job_terminal`, a **channel** reply is advanced the same way, by its stored `job_id`: the
job's reference belongs to the external system, so there is no message reference to resolve. Over
`message(job_id)` (migration `004`), with `reconcile_terminal` still the crash backstop.

It also **deletes this attempt's `assistant.partial` and `reasoning.partial` events**, for every
outcome — the answer replaces the keystrokes, and a failed or retried attempt leaves them behind
too. Bounded to one execution by `conversation_event(execution_id, kind)` (migration `004`);
retention is no longer their only cleanup.

The assistant row carries no `job_id` and no `job_state`: the reply is not itself a queued
turn, and §4.4's non-terminal check reads `user` rows only.

The answer is bounded by `conversation/limits/max_message_bytes` and **truncated with a
marker, never rejected** — the run already happened and its answer must land. The cut is on
a codepoint boundary, not a byte offset: slicing the encoded form at an arbitrary offset can
land mid-codepoint and produce bytes that are not UTF-8, which the column, the JSON payload
and the API response would each reject or mangle in turn.

## The blocked state, and the way out

A turn whose job is `PAUSED` with `session_id IS NULL` cannot finish on its own: `resume_job()`
refuses a paused job with no session for ever, and §4.4 then defers every later turn of that
thread. Without a way out, a conversation only a database edit could free would be
indistinguishable, to its owner, from a slow agent.

So the read path says which it is. Every message carries `blocked` and `blocked_reason`:
`paused` for the ordinary case an operator can resume, `paused_unrecoverable` for the trap.

`POST /api/conversation/threads/{id}/messages/{message_id}/unblock` is the way out. Whoever can
**read** the thread may call it — the owner or an admin — because it grants nothing new, it only
lets the thread move again. It sets `message.job_state = 'terminal'` and **does not touch the
job**: the `PAUSED` row stays for an operator to inspect or clean up through the CLI.

Two guards, both required:

1. the job is `PAUSED` with no session, or the message is already terminal. Marking a
   **resumable** turn terminal would let the next turn run beside it when the job resumes —
   exactly what §4.4 exists to prevent.
2. the turn's newest `execution` is no longer `running`. `PAUSED` with no session also holds
   while a stopped process is still alive — a stop request that timed out, or a CLI pause whose
   short wait gave up — and freeing the turn there would start the next one beside that process.
   A non-`running` execution means an acknowledging path has already finalized it (§5.3).

A refusal is `409`, not `404`: the caller can already see the thread, so hiding the reason would
leave them with a thread that is stuck for no stated cause. An unreachable thread is still `404`.

`conversation_unblock_after` is dispatched after the commit, and it is a **reaction seam, not the
audit path** — see DECISIONS.md for why the `admin_audit` row belongs in this transaction rather
than in an observer.

## Stop

`POST /api/conversation/threads/{id}/stop` stops the thread's running turn (the **Stop** button
under the status line). It has the write gate of a post (`write_refusal`), and the job comes
from the thread, never from the caller: the newest top-level (`depth = 0`) job of the thread's
runs that is `RUNNING` or `PAUSED`. It is read from the runs, not the messages, so a turn a
channel started (Jira, a schedule) stops too. The thread detail says `stoppable` while there is one.

It calls `pause_job` (SIGTERM through the owning runner, capabilities revoked, session kept).
A `PAUSED` job with a session would hold the thread's line for ever, so once the runner says
the process is `dead` the job becomes `DEAD` with `error_class = 'Stopped'` and the message
`terminal`. The next message is then an ordinary turn, and it resumes the stopped turn's
session (`threads.resolve_resume`): type "continue" to go on. There is no Resume button.

While the process is still alive the answer is `409` and the job stays `PAUSED`: freeing the
line then would start the next turn beside it. Stop again to finish. No running turn is `409`.
A stopped message reads `stopped: true`; the panel shows "Stopped. Write a message to
continue." instead of an error, and the run's open tools stop spinning on `run.finished`.

## Retention

`conversation:retention` (`co:ret`, cron `17 3 * * *`) runs four passes in one order that
matters: prune, then retire, then delete, then remove old runs. Pruning first keeps every thread's watermark current,
including ones this pass is about to archive; deleting after them means a thread archived seconds ago
is not also deleted in the same run.

| Pass | Config | What it does |
|---|---|---|
| Prune | `conversation/retention/event_days` (0 = off) | Removes `conversation_event` rows past the window, oldest by `(created_at, id)` first, per conversation, and raises that conversation's prune watermark. |
| Auto-archive | `conversation/retention/idle_days` (90) | Skips a **pinned** thread: a pin is the user saying to keep it. Archives a panel thread whose newest message is older than the window (a thread with no messages falls back to its own `created_at`; `conversation.updated_at` does not vote), through `service.archive(..., reason="idle")`. Skips one whose newest **user** turn is not `terminal`. Re-checked per thread under the conversation row lock the posting path takes, so a post that lands mid-pass keeps the thread. A **channel** thread uses `COALESCE(last_activity_at, created_at)` instead (every timeline write moves it) and is skipped while one of its runs is `running`. |
| Delete | `conversation/retention/archived_days` (0 = off) | Deletes an archived thread and everything under it, one transaction each. A thread whose channel refuses the delete (or whose channel is unknown) is kept and moved to the back of the queue ([conversation-access.md](../architecture/conversation-access.md)). |
| Old runs | `conversation/retention/event_days` (0 = off) | Deletes every `execution` row that is not `running` and **finished** past the window, with its `execution_delta` rows — oldest first, in batches. One age bound for every run, because an active channel thread lives as long as its issue keeps running (CODE-8). The clock is `finished_at`: a run's events age by `created_at`, so a run that started long ago and finished today keeps its row as long as its events. A run with a finished toolbox call that the relay has not projected yet is kept, because the relay finds the thread through the run's row. |

`conversation/retention/outbox_days` is the relay's own, faster cleanup and belongs to
`conversation:relay`, not to this pass.

The prune is what makes a cursor expirable: see
[docs/architecture/conversations.md](../architecture/conversations.md#retention) for the watermark,
the `cursor_expired` answer on both cursor paths, and why the delete is ordered rather than a
cascade.

## Backfill

`conversation:backfill` (`co:ba`) gives the jobs that ended before this module ran their run in
their conversation, so a Jira issue or a mail shows its whole history. It runs in cron:

```bash
agento conversation:backfill [--source jira,outlook] [--agent-view CODE] [--since YYYY-MM-DD] [--limit N] [--dry-run]
```

- **Selection:** terminal jobs at depth 0 with no `execution` row, whose agent_view exists, from
  every source but `conversation`, `subagent` and `e2e` (naming one of these is a usage error).
  The default `--since` is now − `retention/event_days`; with `0` every job is taken.
- **Per job, one transaction:** the job gets its thread (`default_ref`, as a new job does), an
  `execution` row `backfill:<job id>`, `run.started` at the job's start, its run events, and
  `run.finished` (with the answer from `job.output` on success, through the harness's
  `stored_answer` when it has one: an older Claude job kept its raw stream there) at its end. The writers are the
  live ones, with the job's own times, so the run sits in its time place on the timeline. A
  second run finds the execution row and skips the job; `--dry-run` rolls every job back, so its
  counts are real.
- **Run events:** when the harness reads its session files (`session_file` and
  `session_transcript`, today Claude only), the file is split into turns at the user prompts
  and turn *k* goes to the *k*-th job of that session (by start time). A count that does not
  match, no file, an unreadable file or one over 64 MiB gives the **fallback**: start, answer
  and end only.
- **Report:** per source — imported with a transcript, imported with the fallback, errors (by
  exception class, with the job id in the log), and skipped (has a run, no view, outside the
  window).
