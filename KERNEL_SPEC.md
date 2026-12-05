# AmeHarness core, rewritten: specification (v2, 2026-12-05)

This replaces the part of the kernel that decides how seats talk to the board, where they write, how work orders move,
and when checks run. Everything not named here (browser seats, web advisors, direct-API drivers, the UI) stays as it is
and is adapted to the new calls only where it used the removed ones.

v1 was model-checked (every state and interleaving of a small model of it); the appendix maps every finding of that
check to the section of v2 that answers it. The rule behind most answers: **the board records what it is about to act on before it
acts, and every decision is made again from the records when the world may have moved** (another call, the person,
a restart).

## 0. Words

- **Session**: one project. It has a **main workspace** (a folder; usually a git repository) and **seats**. For a git
  main workspace, **main** is the branch the session was created on.
- **Seat**: a CLI conversation the board can start turns in (Claude Code, Codex CLI, agy). A seat has a **role**:
  `lead` (hands work out and accepts it; one per session), `worker` (does work orders), `advisor` (answers only).
  A seat has a **kind** = (harness, model, effort, role); seats of one kind are interchangeable for dispatch.
- **Person**: the human. Talks to the lead, and may talk to any seat directly through the UI.
- **Turn**: one run of a seat's CLI, started by the board, reading a prompt and ending when the CLI process exits.
  An **order turn** works on one order in its checkout; a **conversation turn** has no order and runs read-only in the
  main workspace.
- **Order** (work order): a unit of work with a name, a goal, a body, required checks (zero or more commands), an
  owner (the lead that dispatched it), an assignee seat and, once it has started, its own **checkout**.
- **Checkout**: where an order's turns write. Git: a `git worktree` on branch `hb/<session>/<order>`. Plain folder
  (not git): the main workspace itself, shared by all orders (3.6).
- **Candidate**: the order's work as a fixed thing. Git: the commit the board makes of the whole checkout at the end
  of each order turn (3.3). Plain folder: the folder's tree as scanned at the end of the order's last turn, or at
  `close`.
- **Tree**: content identified by a hash (git: the commit's tree; plain folder: hash of the sorted
  (path, content hash) list).
- **Board job**: a command the board runs on its own: one required check of an order, or a lead's `job`.
- **Event**: something the board records and may wake a seat for (an order changed state, a job finished, a time
  came, a message arrived).

## 1. One channel: board tools over MCP

1.1 The kernel server serves MCP over streamable HTTP at one address. Each turn gets a token valid only while that
turn runs; the token identifies (session, seat, turn, role, order). The server accepts the token at the end of the URL
path (`/mcp/<token>`) or as `Authorization: Bearer <token>`. Every tool call is checked against the token.

1.2 Tools (all of them; nothing else lets a seat change the board):

| tool | who | what it does |
|---|---|---|
| `read_board(what, since?)` | all | pins, the seat's own order card, recent messages addressed to it, order list (lead) |
| `say(to, text)` | all | a message to a seat or the person |
| `ask(text)` | all | a question to the person (shows as waiting for their word) |
| `note(kind, text)` | all | `kind` = `decision` (a decision the seat took, for the record) or `pin` (proposes a rule; lead's pins take effect at once) |
| `mark(seq, op, text?)` | all (the lead on any entry, others on their own) | change an entry's state by the moves its kind allows (close an ask the person answered, adopt or withdraw a pin, set a decision as a pin or overturn it); the board tidies itself (product rule 4) |
| `seat(op, id, harness?, model?, effort?, access?, role?, label?)` | lead | add, change or remove a seat; the person asks the lead for seats (product rule 1) |
| `show(paths)` | all | files/folders to put in front of the person |
| `wake(...)` | all | an alarm for this seat (5) |
| `job(command, text)` | lead | a long command the board runs in the main workspace (e.g. a survey); wakes the lead when it ends |
| `dispatch(name, goal, body, checks[], to \| like, fresh?)` | lead | create an order, or add to one (2.7) |
| `close(name)` | lead | accept the order; the board brings it into main (3.4) and reports back |
| `send_back(name, text)` | lead | return the order to its seat with notes |
| `drop(name, reason)` | lead | abandon the order |
| `hand_back(status, summary, decisions[], artifacts[], unverified[], question?)` | worker, in an order turn | report the order's work; `status` = `done` \| `blocked` \| `failed` |

1.3 A call is decided in one database transaction: it reads the records it depends on, checks them, and writes its
result before it returns. A call whose order is no longer in a state that allows it is refused with the current state
(e.g. `send_back` on an order that is `closing`). Work outside the database (git, processes) is done afterwards by the
board from what the call recorded, never from what the caller saw. So two callers on one order cannot both act on the
same state. Every call returns at once (errors included), so the seat can correct itself in the same turn; `close`
returns "closing" and the result arrives as an event. Exception: `hand_back` is recorded at once and acted on when the
turn ends; a second `hand_back` in the same turn replaces the first.

The heartbeat's meta seats (curator, critic) keep their own read and proposal tools; they are outside this spec.

1.4 A seat's reply text is what it says to whoever started the turn: the sender of the first message the turn took
(the owner, for an order turn); a turn the board itself started (an event, an alarm) answers the person. The board
never parses instructions out of it.

1.5 The person and scripts use the same operations through the board's own CLI and HTTP API (same functions, same
transactions).

1.6 Harness notes (all measured 2026-12-05 against a lab MCP server; `harness-overhaul/devtools/lab_mcp_clis.py`):

- Claude Code: `--mcp-config <turn folder>/mcp.json` with `{"type": "http", "url": ".../mcp/<token>"}`,
  `--strict-mcp-config`, `--setting-sources ""` (so the person's own allow rules never apply to a seat),
  `--permission-mode dontAsk --allowedTools mcp__board__<tool>,…`. Never `--safe-mode` (it disables MCP).
- Codex: `-c mcp_servers.board.url="…/mcp"`, `-c mcp_servers.board.bearer_token_env_var="HB_TOKEN"` (token in that
  variable), and `-c mcp_servers.board.default_tools_approval_mode="approve"`, without which tool calls are refused
  under `approval_policy=never`.
- agy: reads MCP servers only from `<home>/.gemini/config/mcp_config.json`; `--settings` cannot add servers; header
  values are sent literally (no `${VAR}` expansion). So each agy seat has a home folder of its own
  (`<hub>/sessions/<sid>/seats/<seat>/home`), set as `USERPROFILE` and `HOME` for its turns (sign-in comes from the
  system keyring and keeps working). Before each turn the board writes that folder's `mcp_config.json` with
  `{"mcpServers": {"board": {"serverUrl": ".../mcp/<token>"}}}`. Headless agy auto-denies MCP calls unless allowed:
  the turn gets `--settings '{"permissions": {"allow": ["mcp(board/<tool>)", …]}}'` listing exactly the tools of the
  seat's role. The person's own agy configuration is never read or written. In its own home a headless agy edits
  files and runs commands in its working folder without further grants; `--mode plan` cannot call tools at all, so a
  read-only agy seat runs in the default mode with `permissions.deny` (`write_file(<cwd>)`, and `command(*)` at the
  read level) in the same settings, which agy enforces while still calling board tools (all measured 2026-12-05).
  Not yet measured: resuming an agy conversation from that home folder across turns.

## 2. Orders

2.1 States: `queued`, `working`, `checking`, `review`, `closing`, `merged`, `dropped`. `merged` and `dropped` are final.

2.2 Transitions (and only these):

| from | to | when | done by |
|---|---|---|---|
| — | `queued` | `dispatch` with a new name | tool |
| `queued` | `working` | admission starts a turn for it (6.2) | admission |
| `working` | `checking` | the turn ended (process exited) with `hand_back(done)`, and the order has required checks | turn end |
| `working` | `review` | the turn ended with `hand_back(done)` and no required checks; or with `blocked`/`failed`; or without `hand_back` ("undeclared"); or it hit the turn time limit; or it was stopped | turn end |
| `working` | `queued` | the turn died (crash, CLI error, kernel restart) and the order's previous turn did not die: one automatic retry, no return spent | turn end / startup |
| `working` | `review` | the turn died right after a retry of a died turn | turn end / startup |
| `checking` | `review` | settle (4.3): every required check passed; or none failed or missing and some are undecided | settle |
| `checking` | `queued` | settle: a check failed and a return is left (spent now; the failures become order mail) | settle |
| `checking` | `review` | settle: a check failed and no return is left | settle |
| `review` | `queued` | `send_back` with a return left (spent now), or `dispatch(name, …)` adding to it (no return spent) | tool |
| `review` | `closing` | `close` | tool |
| `closing` | `merged` | the close procedure published the order (3.4) | close |
| `closing` | `queued` | the close procedure found a conflict, or a check failing on the integrated candidate, and a return is left (spent now) | close |
| `closing` | `review` | the same with no return left; or a check undecided; or the main workspace has uncommitted changes in files the order changes | close |
| `queued`, `working`, `checking`, `review` | `dropped` | lead or person calls `drop`; a running turn is stopped; the order's undelivered mail is withdrawn | tool |

`close`, `send_back`, `dispatch(name)` and `drop` on a `closing` order are refused: the procedure is short except for
its checks, and it always ends in `merged`, `queued` or `review`, where the lead can act again.

2.3 The owner gets one event whenever its order enters `review` (with the reason, the hand-back, the check results and
the change summary), `merged`, or `dropped` by the person. The event is written in the same transaction as the state
change. Events for a seat that arrive while it works are read together in its next turn.

2.4 A seat runs one turn at a time. An order's checkout is written only by that order's turns, one at a time.

2.5 Pool: `dispatch(..., like=<seat>)` picks an idle seat of the same kind, or creates `<seat>-2`, `<seat>-3`, … up
to the kit limit `pool.max_seats` per kind; at the limit the order waits in `queued` for the first seat of that kind to
become idle. `to=<seat>` names one seat.

2.6 Returns: `orders.max_returns` (kit) is the number of times an order may go back to its seat because of a failed
check, a `send_back` or a conflict. A return is spent when the order moves back to `queued`. With none left the order
goes to `review` instead and the owner is told why. Retries after a died turn and additions are not returns.

2.7 `dispatch` with a name already in use: `queued`, `working`, `checking` → the body is added to the order's mail
(its next turn takes it; a running turn gets it live where possible, 6.3), no state change; `review` → `queued` with
the body as mail; `closing` → refused; `merged`, `dropped` → refused (names are not reused). `fresh` = the order's
first turn starts a new conversation for its seat instead of continuing the seat's conversation.

## 3. Workspaces

3.1 The lead, advisors and conversation turns run in the main workspace **read-only** (their CLI's read-only level)
and never take or wait for anything. The person may edit the main workspace and commit there by hand; to the board,
a commit by the person is just main moving.

3.2 Git checkouts: created when an order's first turn is admitted, from main's current commit. A checkout is free (for
the next turn, or for removal) only once the previous turn's process has exited, not when the order's state changes.
Checkouts are the board's: the person reads them, but edits go through the main workspace or through the lead.

3.3 Candidate (git): when an order turn's process has exited, the board commits everything in the checkout
(`git add -A`, commit on the order branch, message = order name + turn id) and records that commit as the order's
candidate C, in the same transaction as the order's next state. A turn that changed nothing leaves C as it was.
Checks run on C, review shows C, close publishes C's tree. Before and after each check the board resets the checkout
to C (`git reset --hard C`, `git clean -fd`), so a check always sees exactly C and what it writes never becomes part of
the order's work; checks that produce files for people write them to the job's own folder (`HB_JOB_OUT`).

3.4 Close (git) is one procedure run by the board. Every step can be run again from the start (after a restart, or when
main moved), and it decides from the records and the repository as they are then:

- (a) Let M be main's current commit. If M is not an ancestor of C, merge M into the order branch in its checkout.
  Conflict → `git merge --abort`, the conflicting files become order mail, `queued` (2.6). Clean → the merge commit is
  the new candidate C.
- (b) Settle C's required checks (4.3) and wait in `closing` while they run. A failure → `queued` (2.6); undecided →
  `review`.
- (c) Make the commit to publish: S = a new commit with C's tree, parent M, message = order name + goal. Record S in
  the order. Then, one order at a time: if main is checked out in the main workspace, `git merge --ff-only S` there;
  otherwise `git update-ref refs/heads/<main> S M`. Either one leaves main at exactly S or changes nothing. If main
  moved (M is no longer main's commit) → back to (a). If git refuses because the main workspace has uncommitted
  changes in files S changes → `review`, owner told (the person is editing those files).
- (d) Mark the order `merged` with the owner's event, then remove the checkout (the branch is kept).

When the procedure is re-run and main already is S, or contains S, it goes straight to (d). Consequence: main only ever
becomes a tree on which every required check of the order passed; two closes can never publish a combination nobody
checked, because each publication is a fast-forward to one checked commit.

3.5 What a turn changed = the diff between the candidate before the turn and the candidate after it (git:
`git diff --name-status`). This is what the hand-back shows and what the person's view lists.

3.6 Plain folder (not git): the folder is the single checkout. Admission starts an order turn there only when no
order turn and no check job is running in the folder (6.2), and a check job of such an order starts only when no order
turn is running in it (4.1). The candidate is the folder's tree scanned at the end of the order's last turn; `close`
scans again and that scan is the candidate it settles. A check job records the candidate as its key; when the job
starts, the board scans the folder, and if the tree is not the key the job ends undecided without running ("the folder
changed since the turn ended"). Edits the person makes while a check runs cannot be seen (accepted: it is the person's
own folder). `merged` means accepted; there is nothing to publish.

## 4. Board jobs

4.1 One queue for the whole board, first in first out, `jobs.slots` jobs at a time (kit; default 1, since this machine
has one real-window host). Jobs: required checks, a lead's `job`. The only job that waits for something other than a
slot is a check of a plain-folder order while an order turn runs in that folder (3.6); jobs behind it go first.

4.2 A job's record (command, key, order) is written before it starts. A check's key is the tree of the candidate it
was created for, and its result is stored under that key, never under anything read later. Exit 0 = passed; another
exit = failed; cut off at `jobs.timeout_sec` = undecided. Passed and failed are kept and reused for the same
(command, key); undecided is not kept, so the next settle runs that check again. A queued job whose key received a
verdict meanwhile is skipped when its turn comes.

4.3 Settle(order) looks at each required command of the order: is there a kept verdict for (command, tree of C)? If
not, and no job for it is queued or running, it queues one. Then: any failed → the failure route; all passed → the
success route (`checking` → `review`; `closing` → step (c)); some undecided and none missing → `review`. No required
commands = all passed. Settle runs when an order enters `checking` or reaches 3.4 (b), when any of its jobs ends, and at
startup for every order in `checking` or `closing`.

## 5. Alarms

An alarm belongs to a seat and fires once. Kinds: `at`/`in` (a time); `when_command` (the board runs the command every
`wake.when.every_sec` and fires when it exits 0, or at the alarm's latest time, saying the condition did not come true);
`on_job` (a job ends); `on_order` (an order reaches a state). A seat's new alarm of a kind replaces its earlier alarm
of that kind. Firing puts an event in the seat's inbox (6).

## 6. Messages and turns

6.1 Every seat has an inbox: messages to it from the person, other seats, the board's events and alarms. A message is
accepted when it is written to the board's database; the call that sent it returns after that. A message may belong
to an order (dispatch body, additions, returns, check failures, conflicts) or to none.

6.2 Admission (one function; every path that may start a turn calls it: turn end, new message, alarm, job end, pool,
return, addition, the periodic sweep, startup): for each idle seat that is not held (6.4):
- a worker takes its oldest `queued` order (oldest by when it entered `queued`) whose checkout is free and, for a plain
  folder, only if no other order turn runs in the folder; the turn takes that order's mail and every order-free
  message;
- a seat with order-free messages and no order to take runs a conversation turn with them;
- the person's messages come first in every prompt.
A turn starts only through admission.

6.3 While a turn runs, an order-free message (or one of the turn's order) is written into it if the harness reads input
while it works (Claude stream-json). It counts as taken only when the turn's output shows it was read (the adapter's
acknowledgement, as today's live input already reads it; a harness whose adapter says it reads all input before it
leaves counts a written message as read when its turn ends normally); otherwise it goes to the next turn.

6.4 A seat whose turn the person stopped is held: admission starts nothing for it until the person sends it a message
or presses carry on. While held, its orders wait in `queued` with the cause "stopped by you". A person's message to a
held seat releases the hold and is taken first.

6.5 A turn that died (2.2) puts the messages it had taken back in the inbox once; the second time they count as taken
and the person or owner is told the turn failed.

## 7. Processes, startup and the sweep

Every turn has its own runner process (it starts the CLI, reads its stream and settles the turn), every board job its
own job process (it runs the command, records the result and settles the order), and the close procedure runs in a
process of its own; none of them lives inside the kernel server, so restarting the server stops no work. The
server's sweep (every `server.sweep_sec`, and once at startup) runs the board's ordinary functions on what it
recorded, not separate recovery code:
1. A turn recorded as in flight whose runner process is gone (recorded PID and start time no longer match): its CLI
   process, if still alive, is stopped (recorded PID and start time) so that no second writer exists, then the turn is
   handled as died (2.2, 6.5). A live runner is left alone.
2. A job recorded as running whose process is gone: its result is not recorded; it is queued again.
3. Orders in `checking`: settle. Orders in `closing` with no job queued or running: the close procedure runs again
   from (a), after an unfinished merge in the checkout is aborted and the checkout reset to C (3.4 goes straight to (d)
   when main already has S).
4. Admission runs, and jobs that may start are started.

Live input not shown as read goes back to the inbox when its turn ends (6.3), or with the died turn's messages.

## 8. Prompts

A turn's prompt = the fixed part for its role (cacheable prefix) + the messages it takes + for an order turn, its
order card (goal, body, checks, base, last verdicts, last hand-back). Nothing else; seats read more with `read_board`.

## 9. Removed (no compatibility paths)

Text instructions in replies (`[hb]` lines, ```hb blocks, `[worklog]` `[pin]` `[ask]` `[propose]` `[show]` `[check]`
markers) and their executor; the seat-side board CLI (`hb.cmd`, `HARNESS_BOARD_*` command variables); JSON receipts
(`--output-schema`, receipt schema and reconciliation); the per-turn stdio MCP process; `--safe-mode`; look-only stand-in
turns and their adapter arguments; seat-level worktrees and `hb merge`; attributing other turns' changes during a scan;
gate fingerprints from the step log; the "checks kept" logic; the main-workspace lock and workspace waits; hot
replacement of running code (`stage.py promote --while-running`).

## 10. Properties the design must have

- P1 Every message accepted for a seat is eventually taken by a turn of that seat, unless the person dropped or
  cleared it, its order was dropped, or the person stopped the seat and has not released it.
- P2 Every order not final is: `working` (a turn of it runs); `checking` or `closing` (its jobs are queued or running,
  and the job ahead of them is shown); `queued` with its cause shown (seat busy, seat stopped by you, pool full,
  plain folder in use, or about to start); or in `review` (owner told).
- P3 No two turns write one checkout at once. The board moves main only by fast-forwarding it to a published commit,
  one close at a time.
- P4 A verdict is used only for the key recorded before its job started. The board moves main only to a tree on which
  every required check of the order passed.
- P5 The lead, advisors and conversation turns never wait for a workspace.
- P6 Two orders worked in parallel and closed one after the other both reach main, or the second goes back to its seat
  (conflict, or a check failing on the combined tree) or stays in `review` (undecided check, the person editing the
  same files, no return left), with its work kept on its branch. No work is lost.
- P7 After a kernel restart in any state, P1–P6 still hold.

## Appendix: findings of the v1 model check and where v2 answers them

| finding | answered by |
|---|---|
| P1.no-order | conversation turns (0, 6.2) |
| P1.orphan | drop withdraws the order's mail (2.2, P1) |
| P1.redispatch-cycle | one admission, oldest queued first; additions go to `queued` (2.2, 2.7, 6.2) |
| P1.stopped, P1.stopped-person, P2.stop-cause | hold until the person speaks or carries on; person message releases it; cause shown (6.4, P1, P2) |
| P2.busy-return, P3.return-overlap | every return goes to `queued`; turns start only through admission (2.2, 6.2) |
| P2.changed-input, P2.no-job-cached, P2.no-job-empty, P7.job | settle runs on entry, on every job end and at startup; no checks = passed (4.3, 7) |
| P2.conflict-budget | a return is spent only when granted; none left → `review` (2.6) |
| P2.job-queue, P2.ready | P2 names these waits (P2) |
| P3.drop-overlap | a checkout is free only after its writer's process exited (3.2) |
| P3.person, P4.unchecked-result | person commits are main moving; publication is a fast-forward that fails if main moved (3.1, 3.4 c) |
| P4.accept-fail, P4.accept-missing, P4.accept-timeout | close settles every required command and needs a pass for each (3.4 b, 4.3) |
| P4.branch-tip, P6.branch-tip | the board commits the whole checkout as the candidate; S has exactly C's tree (3.3, 3.4 c) |
| P4.live-input, P4.wrong-key, P7.wrong-key | git: checks run on a reset checkout at C, key recorded before start; plain: key fixed, start-scan must match, mid-run edits accepted (3.3, 3.6, 4.2) |
| P4.plain-close | close scans and settles that scan; merged = accepted (3.6) |
| P4.race-edit | one transaction per call; `closing` refuses other mutations (1.3, 2.2) |
| P4.two-closes, P6.late-conflict | merges happen only in the order checkout (a); publication is fast-forward only (c) |
| P6.base-loop | ancestry test instead of the creation base (3.4 a) |
| P6.check-return, P6.check-review, P6.dirty-main | P6 names these outcomes; the work stays on the branch (P6, 3.4) |
| P7.double-writer | a live runner is never taken for dead (PID and start time); a dead runner's CLI is stopped before the retry (7.1) |
| P7.live-mail | live input counts as taken only when the turn shows it read it (6.3, 7) |
| P7.mail | accepted = written to the database (6.1) |
| P7.no-retry, P7.owner | died → one retry through admission; state change and owner event in one transaction (2.2, 2.3) |
| P7.partial, P7.removed | S is recorded before publishing; re-run aborts unfinished merges, resets to C, and goes to (d) when main has S (3.4, 7) |
