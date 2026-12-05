---
title: "Ordered Graceful Restart (implementation plan)"
description: "Plan: board-first, bounded, auto-resuming gateway restart — phases, in-flight request semantics, resume path, flag, tests, rollout"
---

# Ordered graceful restart — implementation plan

> **STATUS: PLAN, NOT SHIPPED BEHAVIOUR.** This page describes work to be done. The only part of it
> that exists in `main-rick` today is the phased restart behind `agent.restart_phased`
> (`aa3e4f5d98`); every "Change" below is a proposal. Nothing here was enabled, restarted or
> measured against a live gateway as part of writing it.
>
> **Audience:** gateway/agent maintainers
> **Sources:** `gateway/restart_phases.py`, `gateway/restart_when_idle.py`, `gateway/run_shutdown.py`,
> `agent/kanban_restart_pause.py`, `agent/restart_soft_stop.py`, `gateway/restart_resume.py`,
> `hermes_cli/boot_recovery.py`, `hermes_cli/kanban_shutdown_park.py`
> **Evidence base:** the 2026-12-03 drain trace (2572 s, 99.4 % held by one wedged worker) and the
> read-only code map taken at `main-rick` `47f2d41688`
> **Last updated:** 2026-12-05
>
> The three existing suites this plan cites were run while writing it, on `main-rick` `47f2d41688`:
> `tests/gateway/test_restart_phased.py` 18 passed; `tests/agent/test_kanban_restart_pause.py` +
> `tests/gateway/test_restart_resume.py` 23 passed.

## 1. Goal and the four phases

A restart request must produce this sequence, and nothing may begin a phase before the previous one
has finished:

| # | Phase | Entry condition | Exit condition | Budget |
|---|-------|-----------------|----------------|--------|
| 1 | **Board stops** | `restart_requested` is set | every owned kanban run is parked with a handoff, and no worker has a model request on the wire | 360 s hard (`restart_board_budget`), target 300 s |
| 2 | **Sessions pause** | phase 1 exit **and** zero mid-request workers (asserted, logged) | every chat turn has soft-stopped or been marked resumable; agent work is idle | 90 s (`restart_sessions_budget`, currently inert — §6.1) |
| 3 | **Gateway restarts** | phase 2 exit, or the hard deadline force point | process exits, supervisor boots the new one | stop reserve 45 s, absolute deadline 600 s |
| 4 | **Resume** | new gateway is up, before the kanban dispatcher opens | every parked card is runnable and every paused session has a turn scheduled | no wall-clock bound; must be complete before dispatch opens |

Worst case is 360 + 90 + 45 = 495 s of wind-down inside a 600 s deadline; the target case (one
short request in flight per worker) is one to two minutes. The drain that motivated this ran 2572 s
with a 3600 s warning interval that never fired — see §2.

**Non-goals.** This plan does not change what a worker *does*, does not touch the provider layer
that produced the 3611 s stream, and does not replace the kanban board's own retry semantics.

## 2. What the evidence says (short form)

The trace (`t_1aff23bb`) and code map (`t_ec8fd94c`) together give five load-bearing facts:

1. **The cue cannot reach a worker that is inside a provider call.** The restart cue is an
   out-of-band steer drained at a tool-batch boundary (`agent/agent_runtime_helpers.py:3162-3198`);
   the 2026-12-03 holder produced **zero tool batches between 09:02:56 and 12:30:07** and never
   saw it. Any design that depends on the model obeying a message fails the exact case that
   matters. The pause must be code-driven.
2. **A worker parked by code already exists under `restart_phased`.** `agent/kanban_restart_pause.py`
   checks before the next provider call (`agent/turn_iteration_prep.py:409-416`) and after the
   response but before its tool calls run (`agent/conversation_loop.py:1809`). That is the correct
   pause point; it is simply not reachable from inside one long request or its retry loop.
3. **Kanban workers *are* counted as live work.** `_idle` counts `managed_turn_count`
   (`gateway/run_shutdown.py:1549` → `gateway/session_runtime_workers.py:19-27`), so the older
   premise "workers do not hold the wait" is false. The board phase's job is not to hide workers
   from the drain; it is to *finish* them first, in order.
4. **Admission stays open during the wait.** `request_restart` says so
   (`gateway/restart_when_idle.py:192`) and the trace shows a didi cron admitted fresh at 12:00:11,
   holding 1804 s of the drain. The kanban dispatcher is gated (`gateway/kanban_watchers.py:300`)
   but cron is not: the gate is `runner._draining or runner._external_drain_active`
   (`gateway/run_bootstrap.py:504-505`), and a phased restart wait is neither.
5. **"Resume" today has three different answers.** Cards: parked, reclaimed by
   `hermes_cli/boot_recovery.py`, respawned — but the handoff is truncated to 2 KB in the new
   worker's context (`hermes_cli/kanban_db_context.py:27,238`). Chat: `resume_pending` +
   `_schedule_resume_pending_sessions` (`gateway/run_startup.py:626-683`). Local voice: deliberately
   nothing (`gateway/restart_resume.py:6-8`; the contract is even pinned by
   `tests/gateway/test_restart_resume.py:165`). Phase 4 has to make all three uniform.

## 3. Definitions (these words decide the implementation)

**"The model request in flight."** One provider call — one HTTP request/response exchange,
including its SSE body — that has already been dispatched when the pause is requested. Not the
turn, not the tool batch, not the retry cycle.

**"Finishing it."** The worker may keep reading that one exchange until either it completes or
`agent.restart_request_completion_cap` (new, default **120 s**, clamped by the remaining board
budget) expires. On completion the response is **kept in memory only**: its tool calls do **not**
run, and nothing is persisted for it (`run_tool_round` persists before it executes, so dropping it
leaves no orphaned call). On cap expiry the stream is aborted by the existing lifetime killer
(`agent/chat_completion_stream_monitor.py:208-239`), the partial text is dropped, and the turn
unwinds to the pause path.

**"Pauses inside the card."** The worker writes a `[handoff]` comment naming what is done, the exact
next step, and any tool calls it is abandoning; then parks the card (run `interrupted`, status
`ready`/`review`, `consecutive_failures` untouched); then exits. The card must never reach
`complete` or `review` as a side effect of a restart, and no further tool call may run after the
pause is decided.

**"No worker is mid-request."** No kanban run owned by this process is `running`
(`count_owned_runs`, `hermes_cli/kanban_shutdown_park.py:164-186`), **and** the managed-worker
census (`gateway/session_runtime_workers.py:19-44`) holds no unit for a worker whose run was parked
in the last 5 s (the SIGTERM window). The second clause is defensive: a parked run whose process
has not yet exited is not "idle work", but it must not overlap the chat soft stop silently — it is
waited for, at most 5 s, and logged if it outlives that.

**"Hard budget."** A monotonic deadline anchored once per request
(`gateway/restart_phases.py:81-86`), never extended by a second request, never extended by work.

## 4. Phase 1 — the board stops

### 4.1 Close every spawn door, not just the kanban one

*Change.* Extend the existing spawn gate to a single predicate, `restart_admission_closed(runner)`,
true from the moment `request_restart` sets `_restart_requested` until the process exits, and wire
it into:

| Door | Today | Change |
|------|-------|--------|
| Kanban dispatch / auto-decompose | gated on `self._restart_requested` (`gateway/kanban_watchers.py:300-303`) | reuse the predicate; unchanged behaviour |
| Cron tick | gated on `_draining or _external_drain_active` (`gateway/run_bootstrap.py:504-505`; `cron/scheduler_tick.py:129-132`) | add the phased wait: `or restart_admission_closed(runner)`. A one-shot due during the hold keeps its grace through `cron/dispatch_hold.py` (already implemented) and fires once after boot |
| Delegation spawn | operator kill switch only (`agent/subagents/spawn.py:637-642`) | `restart_admission_closed()` returns a tool error naming the restart; `action=list/steer/stop/continue` still work (they are control, not spawn) |
| Kanban review/QA spawn | same dispatcher tick | covered by the dispatcher gate |

Why: the trace's cron `cd7cff1da2d9` started *inside* the drain and could never have been part of
the request's plan. A restart that can acquire new work while waiting is not a bounded restart.

### 4.2 Make the pause reachable from inside a request

Two of these checkpoints exist today; the other two are new, and all four are required:

1. **Before the next provider call** — exists (`agent/turn_iteration_prep.py:409-416`).
2. **After the response, before its tool calls** — exists (`agent/conversation_loop.py:1809`);
   `agent/kanban_restart_pause.py:102-112` sets `interrupted` + `turn_exit_reason`.
3. **Before any retry** — *new*: at the top of the retry decision in
   `agent/turn_api_error.py` (the block at `:381-422` that decides retry/fallback), call
   `pause_requested(agent)`; if true, do not retry, park, and exit with the pause reason. This is
   the checkpoint that the 2026-12-03 holder would have hit four times (11:57, 12:08, 12:19, 12:29)
   had it existed.
4. **Inside the request** — *new*: while a board phase is published, the stream lifetime cap used by
   `agent/chat_completion_stream_monitor.py:273` becomes
   `min(agent.stream_max_lifetime or ∞, pause_deadline - now)` where `pause_deadline` is the
   request's arrival + `restart_request_completion_cap`, itself clamped by the remaining board
   budget. The remaining budget is already published as wall-clock `restart_deadline_at`
   (`gateway/run.py:3495-3498`), so a worker computes it from the same record it reads the phase
   from — no new IPC. The existing killer then aborts the connection and raises
   `StreamLifetimeExceeded`, which lands in checkpoint 3.

Tool loops: a **tool batch already executing** is allowed to finish (a subprocess mid-write is not
safe to amputate); results are persisted as they complete, so replay is clean. The **tool calls of
a response that arrives after the pause is decided do not run** — that is the "not after further
tool calls" clause, and it is why checkpoint 2 sits before `run_tool_round` rather than after it.

### 4.3 Carry the handoff the worker actually earned

*Change.* `park_board_stragglers` (`gateway/restart_phases.py:117-126`) currently writes
`TIMEOUT_HANDOFF` unconditionally. Before writing, look for a `[handoff]` comment created in this
run (`task_comments` joined to `current_run_id`); if one exists, do not overwrite it — append one
line, `gateway restart: parked at the <n>s board budget while this handoff was current`, and park.
The park must still precede the signal (`park_owned_runs_best_effort` → `signal_parked`,
`hermes_cli/kanban_shutdown_park.py:189-200`).

*Change.* In `build_handoff` (`agent/kanban_restart_pause.py:62-68`) add: the pending tool calls the
worker is abandoning (name + 300-char argument digest, the same shape as
`gateway/run_resume_evidence.py:23-29`), and the last tool result's first line. Today the handoff is
"last assistant text + git branch/status", which is empty for a worker that was mid-tool-loop.

### 4.4 The hard budget and the transition

*Change 1 — park before publishing.* In `restart_phases.tick` (`:139-152`) `decide_phase` returns
`SESSIONS` the moment `elapsed >= board_s`, and the `SESSIONS` status is published **before**
`park_board_stragglers` runs in the same tick. Reorder: if `elapsed >= board_s`, park first, then
decide and publish. A phase label that says "sessions" while workers are still being killed is a
lie the rollout will read as evidence.

*Change 2 — the budget is the only thing that ends phase 1 early.* `decide_phase` already returns
`SESSIONS` when `live_kanban_runs()==0`; keep that. A worker that finishes and pauses on its own
shortens phase 1; a worker that does not is cut at 360 s with its handoff. Both are "no member
mid-request" at the transition.

*Change 3 — never wait past the budget for a straggler.* Today `park_board_stragglers` is called on
every tick after `board_s`; it is idempotent (`_restart_board_parked`) and best-effort. Add: after
parking, `await` (bounded 5 s) the managed-worker census for those pids. If any survives, log
`restart: worker <pid> survived SIGTERM` and continue — the hard deadline, not the worker, owns the
clock.

## 5. Phase 2 — sessions pause only after the board is quiet

*Change.* Enforce the ordering at the publisher, not in every agent:

* `SESSIONS` is published only after the park (4.4.1) and only when `count_owned_runs() == 0`.
  If it is published with a non-zero count, log
  `restart ordering violated: sessions phase with N live kanban run(s)` at WARNING — this is the
  rollout's tripwire, and it must never be a per-turn database read.
* `agent/restart_soft_stop.py:87-96` already returns False unless the phase is `None`, `sessions` or
  `force`; keep it. With the publisher fixed, "only when no worker is mid-request" holds by
  construction.
* Drop the freshness requirement **when a phase is published**: `pause_requested`
  (`agent/kanban_restart_pause.py:26-36`) currently needs `restart_pending()`, which is False when
  `gateway_state.json` is older than 120 s (`gateway/status.py:1219-1226`). Under the ordered path,
  a published phase is sufficient: the publisher and the worker are the same process, and a fresh
  boot explicitly writes `restart_phase: None` (`gateway/run_startup.py:959`). This closes the code
  map's "housekeeping stall >120 s disables the pause" risk without making a stale file dangerous.
* Republish on every tick, not only on phase change (`gateway/restart_phases.py:144-149`), so an
  external observer (and the drain journal, §10) sees continuous liveness.

Soft stop applies to gateway chat turns only (`agent/restart_soft_stop.py:15-18`). A chat turn
wedged in a provider call gets the same treatment as a worker: checkpoint 3 (§4.2) plus the request
cap, with exit reason `soft_stop_restart_pending` so the gateway writes `resume_pending`
(`agent/restart_soft_stop.py:99-103`).

## 6. Phase 3 — the gateway restarts

*Change 1 — enforce the sessions budget.* `restart_sessions_budget` is parsed and clamped
(`gateway/restart_phases.py:35,48,77`) and never read by `decide_phase` (`:103-114`); a live run
spent 478 s in a "120 s" phase (`gateway.log:24524-24525`). Record `_restart_sessions_at` when
`SESSIONS` is entered and return `FORCE` when `now - sessions_at >= sessions_s`. With defaults
(board 360, sessions 90, reserve 45, deadline 600) the force point stays at 555 s
(`force_at_s`, `:37-39`) and the sessions phase now genuinely ends at 450 s.

*Change 2 — the stop is self-initiated.* `_await_idle_phased` already returns False at the force
point (`gateway/restart_when_idle.py:167-172`) and `force_stop_budgets` zeroes the drain budgets
(`:271-275`), so the process stops itself by 600 s. The 2026-12-03 drain only ended because an
external SIGTERM arrived at 12:29:31; the ordered path must never need one. Log one line at the
force point: `restart deadline: force stop at +<n>s; interrupting <units>`.

*Change 3 — crons and delegations in the last phase.* They do **not** hold the wait at any point
under the ordered path (they are not part of `decide_phase`), and at force:

* Cron runs: `mark_running_jobs_interrupted` (`gateway/run_shutdown.py:1674-1683`) → last status
  `error` with a shutdown reason → `restart_resume.refire_cron_casualties` refires them staggered,
  capped at 6, once, with a loop guard (`gateway/restart_resume.py:54-107`). **Policy: defer** —
  never interrupt a restart-safe job that finishes inside the board budget; otherwise cut and
  refire.
* Delegations: `interrupt_all(resumable=True)` (`gateway/run_shutdown.py:1684-1694`) and the
  delegation auto-resume watcher (`gateway/run_auto_resume.py`) continues them after boot.
  **Policy: hold during phases 1–2, cut at force, resume after boot.** A delegation must never
  extend the deadline; today it holds `_idle` with no bound (code map (d)).

## 7. Phase 4 — resume, for all three kinds of work

### 7.1 Parked cards

Existing machinery is sound: `park_run` sets run `interrupted`, card `ready`/`review`, no retry
spent (`hermes_cli/kanban_shutdown_park.py:95-129`); the dispatcher respawns `ready` cards; boot
recovery reclaims a `running` card whose pid is dead and unblocks untyped `blocked` cards
(`hermes_cli/boot_recovery.py:114-176`). **A parked card never lands in `blocked` and never needs a
manual unblock**: park writes `_retry_status_for_run` (`hermes_cli/kanban_db.py:2247-2259`), and the
only `blocked` a restart can produce is an untyped transient one, which the sweep unblocks. Rick is
never in the resume path.

*Change 1 — stop truncating the handoff.* `_CTX_MAX_COMMENT_BYTES` is 2 KB
(`hermes_cli/kanban_db_context.py:27`), applied to every comment at `:238`; the cs-worker's
2026-12-03 handoff was 12 816 chars, so the respawned worker would have read ~16 % of it. Render
the newest `[handoff]` comment in its own section at up to 8 KB, whether or not it falls inside the
newest-30 window, and keep the 2 KB cap for all other comments. This is the "no lost handoff"
requirement, and it is currently failing silently.

*Change 2 — repair, do not just report.* `count_handoff_missing` (`gateway/restart_resume.py:110-127`)
  counts parks whose comment write failed and files a card for a human. Add a repair step before the
  count: for each interrupted event in the lookback carrying `handoff_missing`, write the same
  code-built handoff the forced path would have written (`FORCE_HANDOFF`), then report only if that
  write also fails.

*Change 3 — dispatch opens last.* `run_phased_boot_recovery` already runs before
  `_start_spawn_background_watchers` (`gateway/restart_resume.py:3-5`;
  `tests/gateway/test_restart_resume.py:121`). Keep that order and add: the dispatcher's first tick
  may not run until the boot sweep has returned, so no card is respawned onto a board the sweep is
  still repairing.

### 7.2 Paused chat sessions

*Change 1 — soft-stopped turns resume as today.* `resume_pending` with reason `restart_interrupted`
  → `_schedule_resume_pending_sessions` synthesizes the turn at boot, or on adapter reconnect
  (`gateway/run_startup.py:626-683`, `gateway/run_adapters_recovery.py:610`). No change.

*Change 2 — hard-killed turns stop being "for a human".* A turn killed mid-request leaves an
admission row in state `unknown`, and `recover_native_sessions` deliberately refuses to bind it
(`gateway/session_authority.py:729-730`); that is the status pinned by
`tests/gateway/test_restart_resume.py:165` (it is a *local voice* test but it encodes the general
contract). Under the ordered path, settle `unknown` admissions **only when all of these hold**: the
row's `owner_epoch` (`persistence/authority/admissions.py`, `AdmissionRecord.owner_epoch`) is the
epoch of the instance that stopped for this restart, the stop receipt is this restart, and the
marker is fresh (inside `_auto_continue_freshness_window`). Settling writes the restart-resume note
the existing path already builds (`gateway/run_resume_evidence.py`, used at `gateway/run.py:1068`)
and schedules one turn. Anything older or unattributable stays paused for a human — the narrower
rule is what makes this safe to automate.

### 7.3 The overnight voice session (Ani's profile)

This is the case with no mechanism today, and it is not hypothetical: Ani runs
`voice.voice_chat_mode: sophon-live` on the default (multiplexed) gateway, and the live voice
registry is process-local by design — "a restart drops the microphone with it, and nothing can be
'still in voice mode' after a boot" (`gateway/active_voice.py:16-19`). An **idle** voice session has
no turn in `_running_agents`, so it gets no `resume_pending` marker, and after boot nobody speaks
again until Rick does.

*Change 1 — record the intent at stop.* Add `active_voice.snapshot()` (leases are the authoritative
set of open sockets) and, in the shutdown path before adapters tear down, write
`<hermes_home>/state/restart_resume_intent.json`:
`[{profile, session_key, session_id, platform: "local", voice: true, at, restart_id}]`, at most 4
entries. Written with the same atomic temp-replace the other state files use.

*Change 2 — trigger one turn after boot.* In `run_phased_boot_recovery`, after adapters are up and
before dispatch opens: for each intent entry, schedule exactly one synthesized empty-text turn on
that session through the LOCAL adapter (the same event shape
`_schedule_resume_pending_sessions` uses, `gateway/run_startup.py:670-673`), with
`resume_reason: restart_interrupted`; delete the entry once claimed (idempotent by `restart_id`, so a
boot loop cannot stack turns). If the voice client has not reconnected yet, the turn still runs in
text mode and its output is stored in the session — when Rick reopens the voice window he reads it
and Ani is mid-conversation rather than mute. If a `[voice-live]` session is re-created first
(`hermes_cli/web_routers/audio.py:194-223`), call `_schedule_resume_pending_sessions` from that
endpoint so the still-pending turn is spoken instead.

*Change 3 — rewrite the contract test.* `tests/gateway/test_restart_resume.py:165` asserts voice
turns are untouched. Under the flag it must assert the opposite (one turn scheduled, idempotent,
deleted after claim), and keep the old assertion for flag-off.

## 8. Flags and configuration

| Key | Default | Meaning |
|-----|---------|---------|
| `agent.restart_ordered` | **false** | Master flag for this plan: ordered phases, bounded request completion, admission closure, resume sweep. Env `HERMES_RESTART_ORDERED`. |
| `agent.restart_phased` | false (live: true) | Existing flag. Stays the prerequisite: `restart_ordered` implies the phased machinery; with `restart_ordered: false` and `restart_phased: true` the gateway behaves exactly as it does today. |
| `agent.restart_request_completion_cap` | 120 | Seconds one in-flight provider request may take after the pause is requested. Clamped by the remaining board budget. |
| `agent.restart_board_budget` | 360 | Phase 1 hard budget (unchanged default). |
| `agent.restart_sessions_budget` | 90 | Phase 2 budget, now actually enforced. |
| `agent.restart_hard_deadline` / `restart_stop_reserve` | 600 / 45 | Unchanged; force at 555 s. |

Rules:

* `load_phase_settings()` (`gateway/restart_phases.py:60-78`) returns settings when **either** flag is
  on, and stamps `settings.ordered`; ordered-only behaviours read `settings.ordered`. Flag off =
  today's code path byte-for-byte, and the flag-off regression tests
  (`tests/gateway/test_restart_phased.py:160-244`) stay green.
* **Re-read the settings when a restart is requested**, not only at boot (`gateway/run_runtime_init.py:32-34`
  is the only reader today). A config edit must apply to the next restart without a boot, otherwise
  rollback costs a restart and the flag is not a safety valve.
* Every new key ships with this page updated and `hermes_cli/config_defaults.py` entry, or
  `tests/ci/test_docs_drift.py` fails the PR (repo rule: a new config key ships with its docs).

## 9. Tests

Existing suites are extended, not replaced. New files are named.

| Test | File | What it pins |
|------|------|--------------|
| Pause at the retry boundary | `tests/agent/test_kanban_restart_pause.py` | A failing provider attempt under a published board phase does **not** start attempt 2; the card is parked with the pause exit reason. |
| Request cap aborts one call | `tests/agent/test_kanban_restart_pause.py` | With `restart_request_completion_cap=0.1` a hanging stream is killed, the turn unwinds to the pause path, and no tool call runs. |
| Handoff names abandoned tool calls | `tests/agent/test_kanban_restart_pause.py` | `build_handoff` includes tool names + arg digest from the dropped response. |
| Straggler park keeps the worker's handoff | `tests/gateway/test_restart_phased.py` | An existing `[handoff]` comment is preserved (one line appended) rather than replaced by `TIMEOUT_HANDOFF`. |
| Park happens before `sessions` is published | `tests/gateway/test_restart_phased.py` | Ordering assertion on the tick's side effects; also asserts the WARNING tripwire when a run is live at publish. |
| Sessions budget is honoured | `tests/gateway/test_restart_phased.py` | Enters `sessions` at 360 s with a live worker, reaches `force` at 450 s, not 555 s. |
| Published phase is honoured when the status file is stale | `tests/agent/test_kanban_restart_pause.py` | Phase present + `updated_at` 10 minutes old ⇒ pause still fires; flag-off still inert. |
| Cron does not admit during a phased wait | `tests/cron/test_scheduler.py` (new case) or a new `tests/cron/test_restart_dispatch_gate.py` | `can_dispatch` is False while `restart_ordered` and a request is pending; a due one-shot keeps its grace and fires once after boot (`cron/dispatch_hold.py`) |
| Delegation spawn refused during wind-down | `tests/agent/subagents/test_spawn_gate.py` (new) | Spawn returns a clear refusal; `list/steer/stop` still work. |
| Handoff is not truncated for the respawned worker | `tests/hermes_cli/test_kanban_db_context.py` (new) | A 12 816-char `[handoff]` renders ≥ 8 KB in `build_worker_context`, and outside the newest-30 window. |
| `handoff_missing` is repaired, not just reported | `tests/gateway/test_restart_resume.py` | Boot writes `FORCE_HANDOFF` for a park whose comment failed; the count then reports zero. |
| Unknown admission is settled only for this restart | `tests/gateway/test_restart_resume.py` | Previous-instance + fresh ⇒ one turn scheduled; foreign instance or stale ⇒ left `unknown`. |
| Voice session gets exactly one turn after boot | `tests/gateway/test_restart_resume.py` (rewrite of `:165`) | Intent recorded at stop, one synthesized turn after boot, entry deleted, second boot schedules nothing. |
| **Kill a worker mid-request (the important one)** | `tests/gateway/test_restart_ordered_e2e.py` (new) | Start a real `agent.managed_worker` whose provider is a local HTTP server that accepts and never responds. Request a restart. Assert: the card is parked with a handoff inside the board budget, the run outcome is `interrupted` and `consecutive_failures` is unchanged, the worker pid is gone by the deadline, the gateway reaches `force` and stops without any external signal, and after a simulated boot the card is `ready` and a second run starts. Then the SIGKILL variant: kill -9 the worker while the request is in flight, run boot recovery, assert the card is reclaimed and respawned and no `handoff_missing` survives. |
| Flag-off regression | `tests/gateway/test_restart_phased.py`, `tests/agent/test_kanban_restart_pause.py` | Every existing flag-off assertion stays green, unchanged. |

The e2e test needs a fake provider, not a live model: a `socketserver` handler that reads the
request and sleeps. That keeps it deterministic and offline. Time is driven by a fake clock where
possible; the e2e asserts *ordering and end state* rather than exact seconds, so it cannot flake on
a loaded box.

## 10. Observability: the drain journal

The trace's biggest evidence gap was that no mid-drain state survived — `gateway_state.json` is a
single slot, and the only unit enumeration was the request line at 11:47:31. Add
`<hermes_home>/state/restart_journal.jsonl`: one append-only line per tick and per event
(`request`, `phase`, `park`, `signal`, `force`, `boot-resume`), holding ids and counts only — phase,
elapsed, `live_kanban_runs`, parked `board/task` ids, managed-unit count, cron/delegation counts,
`restart_id`. Rotate at 1 MB, keep two files. This is what makes the rollout (§11) measurable and
what would have named the 2026-12-03 holder in one line instead of a forensic pass.

## 11. Rollout and rollback

1. **Land inert.** All changes behind `agent.restart_ordered: false`. `main-rick` green, `python
   scripts/check` clean, the full test matrix above green. No behaviour change on the host.
2. **Enable on the host before the next restart**, not during a restart: set
   `agent.restart_ordered: true`, `restart_sessions_budget: 90`, leave the budgets otherwise as they
   are. The flag is re-read at request time (§8), so this is a config edit, not a code deploy.
3. **Measure three restarts** from the journal, not from memory: board phase ≤ 360 s, sessions ≤ 90 s,
   zero `restart ordering violated` lines, `handoff_missing=0`, every parked card back in a runnable
   lane within one dispatcher tick, and the boot-recovery self-check line clean. The overnight voice
   case is checked by hand once (Ani, after a restart: exactly one resume turn, no duplicate).
4. **Then make it the default** (`restart_ordered` default true) in a separate commit, after the
   three measured restarts. Keep `restart_phased` as the documented fallback for one release.
5. **Rollback** = set `agent.restart_ordered: false`; the next restart runs today's phased path
   exactly. Every ordered-only behaviour reads the same settings object, so there is no partial
   state. If the ordered path itself is broken in a way that blocks a restart, the existing
   `force_restart` (`gateway/restart_when_idle.py:292`) still stops the process — the plan adds no
   new way to *prevent* a stop.

No gateway restart is performed by this card. Rollout steps 2–4 belong to whoever owns the host.

## 12. Gap ledger — every finding, and where it is answered

Trace (`t_1aff23bb`) and code map (`t_ec8fd94c`). "Deferred" means deliberately out of this plan,
with the reason.

| # | Finding | Disposition |
|---|---------|-------------|
| T1 | Cue never delivered: zero tool batches for 3h27m | §4.2 — pause is code-driven at four checkpoints, not message-driven |
| T2 | Cue is a module-global one-shot (`_cue_sent`, `tools/kanban_tools.py:681`) | Deferred: irrelevant under the ordered path; the flag-off path keeps today's behaviour and a separate card can harden it if flag-off must live on |
| T3 | 1800 s wedge escape defeated by activity heartbeats (`agent/stream_diag.py:169`, `agent/activity_tracking.py:74-84`) | §4.2/§6 — the ordered path never relies on idle heuristics; the deadline is absolute, and a retrying worker is not treated as progress (its request ends at the cap) |
| T4 | Admission open during the drain (didi cron started 12:00:11) | §4.1 — cron and delegation spawn gates |
| T5 | Parking sweep raised `float - NoneType` (`gateway.log:23621`) | Already fixed in `main-rick`: `_StopContext.elapsed` returns 0.0 before `started_at` (`gateway/run_shutdown.py:205-207`, test `test_restart_phased.py:139`). The ordered path keeps that test; no further change |
| T6 | No mid-drain state snapshot survives | §10 — drain journal |
| T7 | The SIGTERM's origin process is unrecorded | Deferred (forensic, not ordering): the ordered path stops itself at the deadline, so an external SIGTERM is no longer on the critical path. Journal records the force event |
| T8 | Non-phased shutdown park writes no handoff | Deferred by design: the flag-off path stays byte-identical. Ordered path always writes one (§4.3) |
| T9 | Handoff truncated to 2 KB in the respawned worker's context | §7.1.1 |
| C1 | Policy doc `gateway-restart.md` contradicts the code in 9 places; lives in `ricks-policies` | Deferred to that repo (different repository, outside this card). The implementing PR must update it in the same change; tracked as a follow-up card |
| C2 | `restart_sessions_budget` inert; a live run spent 478 s in it | §6.1 |
| C3 | Status stale after 120 s disables worker pause / chat soft stop | §5 — a published phase is honoured regardless of freshness |
| C4 | `live_kanban_runs` counts only runs this pid owns; the phase ends on board rows, not process exits | §3 invariant + §4.4.3 (census wait after park); a worker from a previous generation dies with its gateway, so ownership is sound |
| C5 | Board phase can publish `sessions` before the park runs, in the same tick | §4.4.1 |
| C6 | A forced handoff overwrites a handoff the worker already wrote | §4.3 |
| C7 | `handoff_missing` is only reported | §7.1.2 |
| C8 | Local voice sessions are deliberately left `unknown` / untouched | §7.3 (and the contract test rewrite) |
| C9 | Delegations and cron hold the wait with no bound (non-phased) | §6.3 — not part of the ordered gates; cut at force and resumed/refired |
| A1 | The provider hangs themselves (3611 s and repeated stream drops against `spark-box:deepseek-flash`) | Deferred: a provider/runtime problem, not a restart-ordering one. The plan bounds its *consequence* for a restart only |
| A2 | Chat turns wedged in a provider call cannot soft-stop | §5 — same request cap + retry checkpoint as workers |

## 13. Order of implementation

Four PR-sized steps, each independently testable and each flag-gated:

1. **Reachability** — retry checkpoint, request cap, pause-before-publish, sessions budget, phase
   freshness, handoff content. (§4.2, §4.3, §4.4, §5, §6.1)
2. **Admission closure** — cron and delegation gates, journal. (§4.1, §10)
3. **Resume** — handoff rendering + repair, unknown-admission settlement, voice intent + boot turn.
   (§7)
4. **Default flip + docs** — `restart_ordered` default true, policy-doc correction in
   `ricks-policies`, after three measured restarts. (§8, §11)

Steps 1–3 ship together behind the flag before any of them is enabled on the host: step 1 alone
makes the restart bounded, but without step 3 it would bound it by *losing* work.
