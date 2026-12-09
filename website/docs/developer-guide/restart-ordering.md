---
title: "Ordered Graceful Restart (implementation plan)"
description: "Plan: board-first, bounded, auto-resuming gateway restart — phases, in-flight request semantics, resume path, flag, tests, rollout"
---

# Ordered graceful restart — implementation plan (rev 3)

> **STATUS: PLAN, NOT SHIPPED BEHAVIOUR.** This page describes work to be done. The only part of it
> that exists in `main-rick` today is the phased restart behind `agent.restart_phased`
> (`aa3e4f5d98`); every "Change" below is a proposal. Nothing here was enabled, restarted or
> measured against a live gateway as part of writing it.
>
> **Audience:** gateway/agent maintainers
> **Sources:** `gateway/restart_phases.py`, `gateway/restart_when_idle.py`, `gateway/run_shutdown.py`,
> `agent/kanban_restart_pause.py`, `agent/restart_soft_stop.py`, `gateway/restart_resume.py`,
> `hermes_cli/boot_recovery.py`, `hermes_cli/kanban_shutdown_park.py`
> **Evidence base:** the 2026-12-03 drain trace (2572 s, 99.4 % held by one wedged worker), the
> read-only code map taken at `main-rick` `47f2d41688`, review r1 (comment 8996 on `t_cb8fbeb0`) and
> review r2 (comment 9067 on `t_cb8fbeb0`).
> **Revision:** rev 3, based on `bcf96f7149` (rev 2), which was based on `1e26e11e46` (rev 1). See
> §0 for what changed since r2 and §0.1 for the r1 dispositions carried forward.
> **Last updated:** 2026-12-05
>
> **RAN while writing this revision** (repo `.venv` at `bcf96f7149`, nothing written outside the
> process):
> - `_handle_stream_error(httpx.ReadError, …)` with `_request_cancelled = True` → **retry False**,
>   `result = {'error': None, 'response': None}` (confirms r2's K3: the cancel branch drops the
>   error).
> - A `_StreamingCall` subclass whose `_call()` returns with nothing set (the cancel shape) →
>   **`run()` returns `None`**; the same object with `_abandon_error = RestartPauseError(...)` →
>   **`run()` raises `RestartPauseError`**.
> - The abandon path with visible text delivered → `run()` returns the **partial stub**, not the
>   error; with no deltas or only whitespace/think deltas → `run()` **raises**. So the pause error
>   must bypass the stub explicitly, as r2 said. **Verified the proposed shape**: a `run()` with the
>   `isinstance(error, RestartPauseError)` branch before the stub raises in all three cases (no
>   deltas, invisible deltas, visible text), and 3b's set-`result["error"]`-and-return shape raises
>   through `:3899` too.
> - `_call()`'s `except InterruptedError` arm at `:3677-3680` sets `result["error"]` and returns —
>   the shape 3b must copy, and it reaches `run()`'s `raise error` at `:3899` with no deltas sent.
> - `resolve_stream_max_lifetime(180)` with `stream_max_lifetime: 120` → **180.0**; local stale 900 →
>   **900.0**; `StreamLifetime.exceeded` restarts its clock on a new attempt (`:66-68`).
> - `active_voice` lease open → advance 901 s → prune → **0 leases**.
> - `pragma table_info(task_comments)` → id, task_id, author, body, created_at (**no run column**).
> - live `~/.hermes/config.yaml` → `agent.restart_phased: true`.
>
> The three existing suites this plan cites were last run on `main-rick` `47f2d41688` for rev 1:
> `tests/gateway/test_restart_phased.py` 18 passed; `tests/agent/test_kanban_restart_pause.py` +
> `tests/gateway/test_restart_resume.py` 23 passed. They were not re-run for rev 2 or rev 3 because
> neither revision changes code.

## 0. Changes since r2

Review r2 (`t_cb8fbeb0`, comment 9067) returned REQUEST_CHANGES with **1 Critical** (K3) and
**1 Important** (I7), plus 2 Minors. Dispositions:

| # | Finding (r2) | Disposition | Where |
|---|---|---|---|
| **K3** | The claimed kill chain is false. `_handle_stream_error` returns False on `_request_cancelled` **without** assigning `result["error"]` (`chat_completion_helpers.py:3501-3503`), so `_call` returns with nothing set and `run()` **returns `None`**, not an error. `None` then fails `validate_response_shape` ("response is None", `turn_recovery.py:1579-1580`) and `retry_invalid_response` opens a turn-level retry or an eager fallback (`turn_response_check.py:247,291-301`), so checkpoint 3 never runs. Checkpoint 3b as a raise at the loop top (`:3662`) is outside the inner `try` (`:3665-3676`), so its guard is dead code and the raise dies on the worker thread — outcome again `None`. | **FIXED** | §4.2.4 is rewritten around the **`_abandon_wedged_worker` channel** (`chat_completion_stream_monitor.py:100-114`): the monitor sets `_abandon_error = RestartPauseError(...)` alongside `_request_cancelled` and the abort; `run()` already raises `_abandon_error` (`chat_completion_helpers.py:3891-3899`). The pause error **bypasses** `_partial_stream_stub` even when deltas were sent. Checkpoint 3b now **sets `result["error"]` and returns**, copying the `except InterruptedError` arm (`:3677-3680`), instead of raising. The chain paragraph is rewritten to name the real lines. A new §9 unit test drives a cancelled attempt through `run()` and asserts `RestartPauseError` is raised, not `None` returned. |
| **I7** | The r1 I6 fix creates a double-worker window: `park_all_running` parks foreign workers it cannot signal; `park_run` sets the card `ready`/`review` with `worker_pid = NULL` (`kanban_shutdown_park.py:113-118`); boot recovery's `left_alone` covers only `status='running'` (`boot_recovery.py:128-136`), so the card is respawned while the wedged foreign worker is still alive. Two writers, one card. §4.4 Change 4's "boot recovery leaves it alone" is false for a parked card. | **FIXED** | §4.4 Change 4 no longer parks a card this process cannot signal. Such a card is **counted** for the phase-1 decision, **left `running`** at the budget, and logged (`restart: foreign worker <pid> left running`). Boot then keeps it `left_alone` — today's behaviour. The false sentence at l.305-307 is replaced. |
| **M5** | `now + cap` (§3 l.116) vs `call_started + cap` (§4.2.4 l.204). | **TAKEN** | §3 and §4.2.4 now both say `min(restart_deadline_at, call_started + cap)` and §3 states why `call_started` is the anchor (a call already 120 s old at the pause does not get another 120 s). |
| **M6** | Say how the dynamic check treats the partial-delivery continuation stub. | **TAKEN** | §4.2.4 states it: the pause error bypasses `_partial_stream_stub` via a `RestartPauseError` branch placed before the stub, so the pause reaches the turn whether or not deltas were sent (RAN in all three cases); partial text is dropped, no continuation stub is seeded, and the turn exits `kanban_restart_pause`. |

No finding is deferred. §0.1 carries the r1 table forward unchanged, except the K1 row, which now
points at the r2 K3 fix rather than at the mechanism r2 showed to be unimplementable.

## 0.1 Changes since r1 (carried forward)

Review r1 (`t_cb8fbeb0`, comment 8996) returned REQUEST_CHANGES with 2 Critical, 6 Important and 4
Minor findings. Every one is listed here with its disposition. "FIXED" means the section named is
rewritten so the finding no longer holds.

| # | Finding (r1) | Disposition | Where |
|---|---|---|---|
| **K1** | The request cap never reaches the call already in flight: the lifetime cap is frozen at monitor start (`chat_completion_stream_monitor.py:273`), floored at the stale timeout — 180 s remote, 900 s local (`stream_max_lifetime.py:35-36`, RAN) — and its kill is retried by the inner `_call` stream-retry loop (`chat_completion_helpers.py:3505`, `3658-3675`) before `turn_api_error.py` can see it. | **FIXED** | §4.2 checkpoint 4 is a *dynamic* pause check inside `_poll_until_done` that bypasses `resolve_stream_max_lifetime` entirely and takes the `_abandon_wedged_worker` channel so the kill is not retried (see §0 K3 — rev 2's version of this fix did not actually set an error and was rejected in r2); checkpoint 3b at the top of the `_call` retry loop sets `result["error"]` and returns; checkpoint 3 pauses in `turn_api_error.py`. Codex's retry loop is covered at `codex_runtime.py:1437`; a single in-flight codex attempt is explicitly excluded, with the reason stated. |
| **K2** | The kill-mid-request e2e proves only that the worker ended, not that it paused itself; the straggler park produces the same end state, and a loopback fake provider gets the 900 s local stale ceiling. | **FIXED** | §9: board 30 s / cap 2 s; assert the handoff came from `build_handoff` (never `TIMEOUT_HANDOFF`/`FORCE_HANDOFF`), exit reason `kanban_restart_pause`, park reason `worker pause for gateway restart`, park before `board_s`, and exactly one connection accepted by the fake server. The 900 s local ceiling is named as the reason the cap must not go through the resolver. |
| **I1** | Agent-side gating keys on "a phase is published", but `restart_phase` is published whenever `restart_phased` is on — which it is live — so the new checkpoints would fire with `restart_ordered: false`. A request-time re-read also has to update `runner._restart_phased`. | **FIXED** | §8: `restart_ordered` is published next to `restart_phase` (`run.py:3496-3499`) and every agent-side change keys on it; the request-time re-read (`restart_when_idle.py:195`) re-runs `load_phase_settings()` and reassigns `_restart_phase_settings` **and** `_restart_phased`. |
| **I2** | §5's freshness drop rested on "the publisher and the worker are the same process", which is false: workers are detached (`kanban_db_dispatch.py:3136`), so a phase can outlive its publisher. | **FIXED** | §5: a phase is honoured only while the published wall-clock `restart_deadline_at` is in the future (plus a 5 s margin). Boot still clears the keys (`run_startup.py:959`). The same-process premise is deleted. |
| **I3** | Voice resume misses the overnight case: leases expire after 900 s idle (`active_voice.py:45`, RAN), so an idle session has no lease and writes no intent. Also unnamed: which process serves the endpoint, and how the resume note is attached. | **FIXED** | §7.3: a durable last-voice-session record stamped by `open_session`/`touch_session` (age bound `agent.restart_voice_intent_max_age`, default 12 h, stated); the serving process is named (the gateway process that mounts the dashboard app — `run_api.py:61-175` → `web_server.py:841` → `audio.py:194`); the note is attached by `mark_resume_pending(..., "restart_interrupted")` (`session_lifecycle.py:311-320`), which is what `run_turn_runner.py:1031-1043` turns into `build_resume_recovery_note`. |
| **I4** | "Stop receipt" does not exist in `gateway/` or `persistence/`. | **FIXED** | §7.2: the artifact is named — the `restart_id` of the restart journal (§10) plus the admission row's `owner_epoch` (`persistence/authority/admissions.py:92-105`). The clause now cites both and where each is written. |
| **I5** | Cron refire matches a bare `interrupted` (`boot_recovery.py:34`), so a job cut after a partial outward send can deliver twice. The cron gate covers only the in-process scheduler. | **FIXED** | §6.3: the refire rule is stated (a casualty is refired only when its own delivery record proves nothing may have landed); `CRON_SHUTDOWN_RE` is narrowed to shutdown-specific text. §4.1 now says the gate covers `InProcessCronScheduler` only (`run_bootstrap.py:503-505`) and that external providers are not gated. |
| **I6** | "A worker from a previous generation dies with its gateway" is false; `count_owned_runs` skips non-owned runs (`kanban_shutdown_park.py:82-92`). | **FIXED** | §3/§4.4: phase 1 counts every `running` card whose `worker_pid` is alive (`_worker_alive`, `kanban_db_dispatch.py:373-386`), not just owned ones; the budget parks them all and signals only the owned ones. |
| **M1** | `task_comments` has no run column. | **TAKEN** | §4.3 uses `created_at >= task_runs.started_at` for the current run (RAN: the table is id, task_id, author, body, created_at). |
| **M2** | What happens to a tool batch still running at the 360 s SIGTERM. | **TAKEN** | §4.2: "results are persisted as they complete" is qualified — a killed call's outcome is recorded as UNKNOWN by the existing `run_resume_evidence.py:49` path, which is cited as the answer rather than invented. |
| **M3** | The handoff text "work on disk survives" is a claim nobody verifies (this was I3 in the round before r1). | **TAKEN** | §4.3: both `build_handoff` and the two gateway-written handoffs are reworded to say what is true — completed writes survive, an in-flight write may be partial — and the claim is framed as guidance for the resumed worker, not as a fact the parking code asserts. |
| **M4** | With board 360 / sessions 90, the sessions phase ends at 450 s but force is at 555 s; what happens in between? | **TAKEN** | §6.1 states it: the gateway keeps serving, admission stays closed, held delegations stay held, and the wait returns idle the moment it can; force at 555 s cuts whatever is left. |

No finding is deferred. The two deferrals r1 did not ask for remain in §12 (T2, T7, T8, C1, A1) and
are unchanged.

## 1. Goal and the four phases

A restart request must produce this sequence, and nothing may begin a phase before the previous one
has finished:

| # | Phase | Entry condition | Exit condition | Budget |
|---|-------|-----------------|----------------|--------|
| 1 | **Board stops** | `restart_requested` is set | every owned kanban run is parked with a handoff; every foreign live worker is counted and left alone (§4.4.4); no worker this process can signal is still mid-request | 360 s hard (`restart_board_budget`), target 300 s |
| 2 | **Sessions pause** | phase 1 exit **and** no owned run live (asserted, logged); a foreign worker may still be alive and is logged, not waited for | every chat turn has soft-stopped or been marked resumable; agent work is idle | 90 s (`restart_sessions_budget`, currently inert — §6.1) |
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
   pause point; it is simply not reachable from inside one long request or its retry loop — which is
   what §4.2 checkpoints 3b and 4 add.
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
turn, not the tool batch, not the retry cycle. For `api_mode == "codex_responses"` the same
definition applies to one `relay_llm.stream` physical attempt.

**"Finishing it."** The worker may keep reading that one exchange until either it completes or the
dynamic pause deadline (§4.2.4) expires. The deadline is
`min(restart_deadline_at, call_started + agent.restart_request_completion_cap)` — where
`call_started` is the wall-clock start of the current stream attempt, read by the monitor at every
poll, and **not** routed through `resolve_stream_max_lifetime`, whose floor makes a 120 s cap 180 s
remote and 900 s local (RAN; `agent/stream_max_lifetime.py:35-36`). The anchor is `call_started`, not
`now` (r2 M5): a call that is already 120 s old when the pause is published gets **no** extra time,
because the budget is meant to bound the call, not extend it — the pause deadline never exceeds
`restart_deadline_at` either. On completion
the response is **kept in memory only**: its tool calls do **not** run, and nothing is persisted for
it (`run_tool_round` persists before it executes, so dropping it leaves no orphaned call). On
deadline expiry the stream is aborted by the abandon path (§4.2.4), the partial text is dropped, and
the turn unwinds to the pause path with `turn_exit_reason = kanban_restart_pause`.

**"Pauses inside the card."** The worker writes a `[handoff]` comment naming what is done, the exact
next step, and any tool calls it is abandoning; then parks the card (run `interrupted`, status
`ready`/`review`, `consecutive_failures` untouched); then exits. The card must never reach
`complete` or `review` as a side effect of a restart, and no further tool call may run after the
pause is decided.

**"No worker is mid-request."** Two clauses, both required, plus the foreign-worker exception r2's
I7 forced:
1. **Owned runs:** no kanban run this process owns is `running` — `count_owned_runs`
   (`hermes_cli/kanban_shutdown_park.py:164-186`), where "owned" is the `owner_admitted` pid being
   this process or the worker being its direct child (`:80-92`).
2. **Every run, owned or not — counted, not necessarily parked:** no `running` card on any live board
   has a live worker process — `status='running' AND worker_pid IS NOT NULL` filtered through
   `_worker_alive(pid, worker_started_at)` (`hermes_cli/kanban_db_dispatch.py:373-386`, which also
   rejects a recycled pid). This is the clause r1's I6 added: kanban workers are detached
   (`start_new_session=True`, `kanban_db_dispatch.py:3136`) and outlive the gateway that spawned
   them, so clause 1 alone can report zero while a worker from a previous generation is mid-request.
   **r2's I7 limit:** a live worker this process cannot signal is counted for the phase-1 decision
   but **not parked** (§4.4 Change 4). Parking it would clear `worker_pid` and set the card `ready`
   while the process is still alive, and boot recovery's `left_alone` covers only `status='running'`
   (`hermes_cli/boot_recovery.py:128-136`), so the dispatcher would respawn a second worker beside
   it. Phase 1 therefore exits on "every owned run parked, and every foreign live worker logged and
   left `running`", not on "zero live workers".

The managed-worker census (`gateway/session_runtime_workers.py:19-44`) adds a third, defensive
clause: it must hold no unit for a worker whose run was parked in the last 5 s (the SIGTERM window).
A parked run whose process has not yet exited is not "idle work", but it must not overlap the chat
soft stop silently — it is waited for, at most 5 s, and logged if it outlives that.

**"Hard budget."** A monotonic deadline anchored once per request
(`gateway/restart_phases.py:81-86`), never extended by a second request, never extended by work.
Its wall-clock projection (`restart_deadline_at`) is the only thing an agent outside this process
may trust (§5).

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

**Scope limit, stated because r1 asked for it.** The cron gate above is installed on the
**in-process scheduler only**: `gateway/run_bootstrap.py:503` reads `isinstance(cron_provider,
InProcessCronScheduler)` and only that branch gets `can_dispatch`. A profile whose cron runs under a
separate provider (a standalone `hermes cron` process, a systemd timer, another profile's scheduler)
is **not** gated by this plan and can admit a job during the wait. That is acceptable only because
such a job is not owned by this gateway's `_idle` either — it cannot hold the wait — but it can
still add load while the board drains, and the plan says so rather than implying a global gate.

Why the gate matters: the trace's cron `cd7cff1da2d9` started *inside* the drain and could never
have been part of the request's plan. A restart that can acquire new work while waiting is not a
bounded restart.

### 4.2 Make the pause reachable from inside a request

Checkpoints 1, 2, 3, 3b and 4, in the order a worker hits them, plus the codex retry boundary
(item 5). 1 and 2 exist today; 3b, 4 and 5 are new and are the ones that make r1's K1 false, as
corrected for r2's K3. 3 (turn level) is changed to handle a pause error before anything else
classifies it. All of them call the same pair:
`pause_requested(agent)` (§8 — keyed on `restart_ordered`) and `pause_run(messages)`.

1. **Before the next provider call** — exists (`agent/turn_iteration_prep.py:409-416`).
2. **After the response, before its tool calls** — exists (`agent/conversation_loop.py:1809` →
   `pause_after_response`, `agent/kanban_restart_pause.py:102-112`); it sets `interrupted` +
   `turn_exit_reason = kanban_restart_pause`.
3. **Before any retry, at the turn level** — the block at `agent/turn_api_error.py:381-422`. This
   is now the *fallback* checkpoint, not the primary one: it only runs after the inner stream-retry
   loop is exhausted, which is exactly why r1's K1 held. It stays because a turn-level retry can
   still be reached by an error that the inner loop does not retry (a 429, an auth failure).
   *Change:* at the **very top** of `handle_api_error`, before
   `recover_before_classification` (`agent/turn_api_error.py:84-89`, which can return
   `_verdict("continue")` and swallow the error into a retry), handle
   `RestartPauseError` first: `pause_run(messages)`, and return an interrupted result carrying
   `turn_exit_reason = kanban_restart_pause` (built the same way as checkpoint 2's exit). Then the
   general `pause_requested(agent)` check runs before classification; if true, the same exit.
4. **Inside the request — the dynamic pause deadline** — *new*, and the fix for K1.
   In `_poll_until_done` (`agent/chat_completion_stream_monitor.py:262-301`), beside the existing
   `self._check_stream_lifetime()` at `:298`, add `self._check_restart_pause()`:
   * Reads the published record once per poll (it is a small file, read at 0.3 s cadence only while
     a call is open, and only when `restart_ordered` is published — flag off costs one dict lookup
     on a cached record).
   * Honours it only while `restart_deadline_at` is in the future (§5) and a phase is published.
   * Computes `pause_deadline = min(restart_deadline_at, call_started + restart_request_completion_cap)`
     (§3; `call_started` is the attempt's own start, so an old call gets no fresh budget) and, once
     `time.time() >= pause_deadline`, performs **the lifetime killer's own sequence**
     (`:208-239`): `_cancel_current_stream_attempt("restart_pause_kill")`,
     `clients.close_once("restart_pause_kill")`, `_shutdown_stale_attempt_socket(...)`, and then the
     part that makes the kill final — it takes **the abandon channel**
     (`_abandon_wedged_worker`, `:100-114`), not the plain cancel:
     1. `self._request_cancelled["value"] = True` **before** the abort, so the worker's transport
        error is treated as a cancel, not a network error;
     2. `self._abandon_error = RestartPauseError("gateway restart: pausing this card …")`;
     3. `self._call_done.set()` so the monitor stops and `run()` proceeds to translate the outcome.

   * **Why the abandon channel and not just `_request_cancelled` (K3).** r2 is right: the plain
     cancel is not enough. `_handle_stream_error` returns False on `_request_cancelled` **without
     setting `result["error"]`** (`agent/chat_completion_helpers.py:3501-3503`), so `_call` returns
     with nothing set and `run()` falls through to `return None` (`:3890-3905`) — `error`, `response`
     and `_abandon_error` are all None. **RAN** at `bcf96f7149`: the cancel branch gives
     `retry False | result {'error': None, 'response': None}`, and that shape makes `run()` return
     `None`. `_abandon_error` is the existing channel that fixes exactly this: `run()` raises it
     whenever it is set (`:3891-3899`), and **RAN**: the same object with `_abandon_error =
     RestartPauseError(...)` raises instead of returning None.
   * **The pause error bypasses `_partial_stream_stub`.** `run()`'s stub branch (`:3897-3898`)
     returns a continuation stub whenever `deltas_were_sent["yes"]` — **RAN**: with visible text
     delivered, `run()` returns the stub and the error never reaches the turn. For a pause that is
     wrong: the stub would make the loop continue from partial text on a card that is being parked.
     So `run()` gets one new branch **before** the stub: `if isinstance(error, RestartPauseError):
     raise error`, so the pause reaches the turn whatever `deltas_were_sent` says (RAN: without that
     branch, visible text gives the stub; with it, the raise happens in both cases). The abandon
     path also skips `_forget_invisible_deltas` for a pause, which would otherwise log the pause as
     an undelivered stream failure — noise on a deliberate stop, and it resets delivery tracking
     that the pause does not use. The partial text is dropped with the attempt. This is r2's M6 and
     the reason K1's fix must be named in full rather than left as "set the flag".
   * `_request_cancelled` still does its own job — it stops the **inner** retry: `_handle_stream_error`
     returns False immediately on it (`:3501-3503`) so `_call` does not open attempt 2. The error
     then surfaces through the abandon channel rather than `result["error"]`.
   * It never consults `self._lifetime` and never calls `resolve_stream_max_lifetime`: the 180 s /
     900 s floor is the exact reason a configured cap cannot be reused here.

   **The chain, named end to end (r2 K3).** Monitor deadline reached → `_request_cancelled` set →
   abort → `_abandon_error = RestartPauseError` → worker unwinds with a transport error →
   `_handle_stream_error` returns False on `_request_cancelled` (no retry, no attempt 2) →
   `_call` returns → `run()` raises `_abandon_error` (`:3891-3899`) → `perform_api_call` lets it out
   (`agent/turn_api_call.py:162` is never reached on a raise) → `_run_api_retry_loop` catches it as
   `api_error` (`agent/conversation_loop.py:1621-1626`) → `handle_api_error` — checkpoint 3 — sees
   `RestartPauseError` as an exception and pauses. The turn-level `validate_response_shape` /
   `retry_invalid_response` path (`turn_response_check.py:247`) is **never entered**, because there
   is no `None` response to validate.

   **Checkpoint 3b — top of the `_call` retry loop.** Beside the existing
   `if self.agent._interrupt_requested:` at `agent/chat_completion_helpers.py:3662-3664`, add the
   same pause check. When it is true, **set `self.result["error"] = RestartPauseError(...)` and
   `return`** — the same shape as the `except InterruptedError` arm at `:3677-3680` — instead of
   raising. Raising there was r2's finding: the check at `:3662` sits **outside** the inner `try`
   (`:3665-3676`) that calls `_handle_stream_error`, so a raise escapes `_call` on the worker thread
   and dies with it, leaving `result` unset — outcome `None` again (**RAN**). Setting `result` and
   returning goes through the same channel the interrupt already uses, and the pause branch added
   above for checkpoint 4 (`if isinstance(error, RestartPauseError): raise error`) makes it reach the
   turn **whatever `deltas_were_sent` says** — that matters here, because 3b can follow an earlier
   attempt that already delivered text, and the plain stub branch would otherwise turn the pause into
   a continuation. With no deltas sent it would have raised at `:3899` anyway.
   `_handle_stream_error` gets one line at its top — `if isinstance(e, RestartPauseError):
   self.result["error"] = e; return False` — so a pause raised from *inside* the wire call is
   **never** retried, never classified as a timeout, and never falls into the
   `StreamLifetimeExceeded` transient branch at `:3505`.

   This is the checkpoint the 2026-12-03 holder would have hit at 11:57, 12:08, 12:19 and 12:29 —
   the four retries the trace shows — *before* the next attempt opened, so it would have stopped the
   retry cycle rather than letting it run another 600 s.

5. **Codex — covered at the retry boundary, excluded inside the attempt.** `api_mode ==
   "codex_responses"` does not use `chat_completion_stream_monitor.py`: it streams through
   `relay_llm.stream` inside `run_codex_stream`, with its own attempt loop
   (`agent/codex_runtime.py:1437`) and its own interrupt check at `:1440-1441`. **Change:** add the
   pause check beside that interrupt check and **raise** the same `RestartPauseError`. The thread
   this runs on (corrected at implementation — r3 reviewer note 2): `run_codex_stream` is reached
   through `_stream_codex_passthrough` → `agent._interruptible_api_call` →
   `interruptible_api_call` → `_NonStreamRequest(agent, api_kwargs).run()`
   (`agent/chat_completion_helpers.py:1250-1263`), so the call runs on that request's **worker
   thread**, not on the caller's. Raising is still the right shape there — unlike checkpoint 3b —
   because `_NonStreamRequest._call`'s `except Exception` stores the error in
   `result["error"]` (`agent/chat_completion_nonstream.py:76-92`) and `run()` re-raises it on the
   caller's thread (`:314-315`), which is what reaches `_run_api_retry_loop`'s
   `except Exception as api_error` (`agent/conversation_loop.py:1621-1626`) and lets the
   turn-level checkpoint 3 pause. The `direct_api_call` inline path (cron, delegated children)
   re-raises on the caller's thread directly. Either way a codex turn pauses instead of opening
   attempt 2.
   **Explicitly excluded:** one in-flight codex *attempt* is not
   bounded by this plan, because nothing in that path owns a per-attempt clock (there is no
   `StreamLifetime` in `codex_runtime.py`). A codex attempt that never returns is therefore ended
   only by the board budget's straggler park (`restart_phases.py:117-126` → `signal_parked`). This
   is stated, not papered over: adding a lifetime monitor to the codex path is a separate change
   and is listed in §12 as A3.

**Tool loops.** A **tool batch already executing** is allowed to finish (a subprocess mid-write is
not safe to amputate). "Results are persisted as they complete" holds for finished calls only: a
call killed by the SIGTERM at the board budget has no recorded result, and the existing resume
evidence path already tells the resumed model so — the note names each unanswered call as
`outcome UNKNOWN; they may have run` (`gateway/run_resume_evidence.py:31-50`, wired into
`build_resume_recovery_note` at `gateway/run.py:1030-1069`). That is the answer for M2; no new
mechanism is invented for it. The **tool calls of a response that arrives after the pause is
decided do not run** — checkpoint 2 sits before `run_tool_round`, not after it.

### 4.3 Carry the handoff the worker actually earned

*Change.* `park_board_stragglers` (`gateway/restart_phases.py:117-126`) currently writes
`TIMEOUT_HANDOFF` unconditionally for every card it parks. Before writing, look for a `[handoff]`
comment written during the **current run**: `task_comments` has no run column (RAN: id, task_id,
author, body, created_at), so
the join is `task_comments.created_at >= task_runs.started_at` for the card's `current_run_id`
(`task_runs` has `started_at`, `hermes_cli/kanban_db.py:952`). If such a comment exists, do not
overwrite it — append one line,
`gateway restart: parked at the <n>s board budget while this handoff was current`, and park.
The park must still precede the signal (`park_all_running` → `signal_parked`,
`hermes_cli/kanban_shutdown_park.py:189-200`).

*Change.* In `build_handoff` (`agent/kanban_restart_pause.py:62-68`) add: the pending tool calls the
worker is abandoning (name + 300-char argument digest, the same shape as
`gateway/run_resume_evidence.py:23-29`), and the last tool result's first line. Today the handoff is
"last assistant text + git branch/status", which is empty for a worker that was mid-tool-loop.

*Change (M3).* The three handoff texts stop asserting a fact nobody checks. Today
`build_handoff` says "files on disk are intact" (`kanban_restart_pause.py:67`), and
`TIMEOUT_HANDOFF` / `FORCE_HANDOFF` say "Work on disk survives" (`restart_phases.py:131,135`).
Reword all three to: **"Writes that completed before the pause are on disk; a tool call that was
mid-write may be partial — check the file before re-running it."** The parking code cannot verify
disk state, so it must not claim it; the resumed worker is told to check, which is the only honest
instruction.

### 4.4 The hard budget and the transition

*Change 1 — park before publishing.* In `restart_phases.tick` (`:139-152`) `decide_phase` returns
`SESSIONS` the moment `elapsed >= board_s`, and the `SESSIONS` status is published **before**
`park_board_stragglers` runs in the same tick. Reorder: if `elapsed >= board_s`, park first, then
decide and publish. A phase label that says "sessions" while workers are still being killed is a
lie the rollout will read as evidence.

*Change 2 — the budget is the only thing that ends phase 1 early.* `decide_phase` already returns
`SESSIONS` when `live_kanban_runs()==0`; keep that, but redefine `live_kanban_runs` to the §3
two-clause count (owned runs **plus** every live worker process on every live board, owned or not). A
worker that finishes and pauses on its own shortens phase 1; a worker that does not is cut at 360 s
with its handoff. A **foreign** worker that cannot be signalled keeps `live_kanban_runs` non-zero for
the full budget, and then `elapsed >= board_s` (`gateway/restart_phases.py:112`) advances the phase
anyway — it is logged and left `running` (§4.4 Change 4), never waited for past the budget. That is
the only case where phase 2 begins with a live kanban worker, and §5's WARNING tripwire must not fire
for it: the tripwire counts **owned** runs, not the §3 clause-2 count.

*Change 3 — never wait past the budget for a straggler.* Today `park_board_stragglers` is called on
every tick after `board_s`; it is idempotent (`_restart_board_parked`) and best-effort. Add: after
parking, `await` (bounded 5 s) the managed-worker census for those pids. If any survives, log
`restart: worker <pid> survived SIGTERM` and continue — the hard deadline, not the worker, owns the
clock.

*Change 4 (I6, corrected for I7) — count every live worker; park only the ones this process can
signal.* `park_owned_runs` only parks runs whose `owner_admitted` pid is this process or whose worker
is its child (`hermes_cli/kanban_shutdown_park.py:80-92`). Two separate needs, and r2's I7 is right
that rev 2 conflated them:

1. **Count.** The phase-1 decision must see every live worker, owned or not, so
   `live_kanban_runs` (§4.4 Change 2) counts every `running` card on every live board whose
   `worker_pid` passes `_worker_alive` (`hermes_cli/kanban_db_dispatch.py:373-386`, which also
   rejects a recycled pid). A foreign worker therefore keeps phase 1 open for its full budget even
   though this gateway cannot end it.
2. **Park, only where a signal can follow.** Add `park_all_running(handoff)` but make it
   **refuse foreign cards**: select `status='running' AND worker_pid IS NOT NULL`, filter
   `_worker_alive`, then partition on `_owned_by_this_process` (`:80-92`). Owned cards are parked
   with `park_run` and signalled (today's path). A **foreign** card is **not parked** — it is counted
   and logged, `restart: foreign worker <pid> on <board>/<task> cannot be signalled; left running`,
   and it stays `running` with its `worker_pid` intact at the budget.

**Why a foreign card must not be parked (I7).** `park_run` writes `status = retry_status` and
`worker_pid = NULL` (`hermes_cli/kanban_shutdown_park.py:113-118`). Boot recovery treats a
`status='running'` row with a live pid as `left_alone` (`hermes_cli/boot_recovery.py:128-136`) and
never touches a `ready` row with a live foreign worker at all — so a parked foreign card is
respawned by the dispatcher while the wedged foreign worker is **still alive in the same workspace**.
Two writers on one card is worse than a card that misses its budget: it can corrupt the card's
state, double-spend a retry, or interleave two runs' writes. Leaving it `running` is exactly today's
behaviour, and boot keeps it `left_alone`.

What a foreign worker does on its own is unchanged from rev 2 and guaranteed by §4.2.1/2: once the
phase is honoured under §5's deadline bound, its next checkpoint pauses it, and its own pause path
(§4.2.4) parks it from the worker side — a park this process never wrote. If it never reaches a
checkpoint, it stays `running`, boot leaves it alone, and the next restart's budget counts it again.
That is the residual gap, and it is written down here rather than hidden: a foreign worker wedged
inside one provider call is not killable by this gateway, and the plan deliberately does not pretend
otherwise by writing a park it cannot back with a signal.

The phase-1 exit condition (§3 clause 2) therefore cannot be "zero live workers" when a foreign
worker is wedged. It is: **every owned run parked, and every live worker either parked by this
process or logged as foreign and left alone at the budget.** The ordering guarantee (workers first,
sessions after) still holds because a foreign worker's own pause path is bounded by the same
deadline the gateway enforces (§5).

*Wiring:* `park_board_stragglers` (`gateway/restart_phases.py:117-126`) calls `park_all_running`
instead of `park_owned_runs_best_effort`, and `signal_parked` receives only the owned subset it
returns. The handoff rules of §4.3 apply to the owned subset; a foreign card gets no comment written
on its behalf, because nothing about its run is ending.

## 5. Phase 2 — sessions pause only after the board is quiet

*Change.* Enforce the ordering at the publisher, not in every agent:

* `SESSIONS` is published only after the park (4.4.1) and only when the **owned** run count is zero
  (`count_owned_runs`, `hermes_cli/kanban_shutdown_park.py:164-186`). A foreign worker cannot be
  waited for (§4.4.4), so it is deliberately not part of this gate. If `SESSIONS` is published with
  a non-zero **owned** count, log
  `restart ordering violated: sessions phase with N live kanban run(s)` at WARNING — this is the
  rollout's tripwire, and it must never be a per-turn database read.
* `agent/restart_soft_stop.py:87-96` already returns False unless the phase is `None`, `sessions` or
  `force`; keep it. With the publisher fixed, "only when no worker is mid-request" holds for every
  worker this process can end. A foreign worker that survives the budget is the one exception, and
  it is logged rather than asserted away (§4.4 Change 4).
* **Drop the freshness requirement, bound by the deadline instead (I2).** `pause_requested`
  (`agent/kanban_restart_pause.py:26-36`) currently needs `restart_pending()`, which is False when
  `gateway_state.json` is older than 120 s (`gateway/status.py:1219-1226`). r1's I2 is right that
  replacing that with "a phase is published" is unsafe: the publisher and the worker are **not** the
  same process — workers are detached subprocesses (`start_new_session=True`,
  `kanban_db_dispatch.py:3136`) that outlive the gateway — so a phase can be left in the file by a
  gateway that died without booting again. The rule is therefore:

  > An agent honours a published phase only while **all** of these hold: `restart_ordered` is true
  > in the record; `restart_phase` is one of `board`/`sessions`/`force`; and
  > `restart_deadline_at` (wall clock, published by `gateway/run.py:3496-3499`) is more than 5 s in
  > the future. Anything else is treated as "no restart" and the agent keeps working.

  This bounds the pause by the same deadline the gateway enforces, so a dead publisher cannot make
  workers pause forever; the worst case is one restart's worth of budget. A fresh boot additionally
  writes `restart_phase: None` and `restart_deadline_at: None` (`gateway/run_startup.py:959`), so the
  window is closed twice.
* Republish on every tick, not only on phase change (`gateway/restart_phases.py:144-149`), so an
  external observer (and the drain journal, §10) sees continuous liveness.

Soft stop applies to gateway chat turns only (`agent/restart_soft_stop.py:15-18`). A chat turn
wedged in a provider call gets the same treatment as a worker: checkpoint 3 (§4.2) plus the dynamic
pause deadline, with exit reason `soft_stop_restart_pending` so the gateway writes `resume_pending`
(`agent/restart_soft_stop.py:99-103`). Chat turns are not kanban workers, so
`pause_requested`'s `HERMES_KANBAN_TASK`/dispatcher-owned guard does not apply to them; the monitor's
check therefore uses a *second* predicate, `restart_pause_deadline_reached(agent)`, that is true for
any turn under a live ordered phase and is consumed differently per surface: a worker pauses its
card, a chat turn soft-stops.

The surface split also follows the phase order: `pause_surface` returns `chat` only in
`sessions`/`force` — the same rule `soft_stop_requested` already enforces — so a chat turn keeps
working through the `board` phase. Pausing chat in `board` would soft-stop a gateway turn on any API
error, stream retry or the request-completion cap while the board is still draining, which is the
opposite of "board first, sessions last". Kanban workers pause in every phase.

Both the worker latch (`pause_requested`) and the chat surface key on the §5 bound, not on the 120 s
`updated_at` freshness of `restart_pending()`: the ordered publisher republishes the record on every
wait tick (throttled to ~1/s), so a snapshot is fresh by construction, and a worker must still pause
while its copy is older than the runtime-status TTL as long as the published deadline is live.

## 6. Phase 3 — the gateway restarts

*Change 1 — enforce the sessions budget.* `restart_sessions_budget` is parsed and clamped
(`gateway/restart_phases.py:35,48,77`) and never read by `decide_phase` (`:103-114`); a live run
spent 478 s in a "120 s" phase (`gateway.log:24524-24525`). Record `_restart_sessions_at` when
`SESSIONS` is entered and return `FORCE` when `now - sessions_at >= sessions_s`. With defaults
(board 360, sessions 90, reserve 45, deadline 600) the force point stays at 555 s
(`force_at_s`, `:37-39`) and the sessions phase now genuinely ends at 450 s.

**The 105 s between 450 s and 555 s (M4).** When sessions ends at 450 s the gateway is not idle yet
or it would already have returned. In that window the gateway **keeps serving normally**: admission
stays closed (§4.1), held delegations stay held, chat turns already soft-stopped stay stopped, and
the wait polls at 0.1 s (`restart_when_idle.py:179`) and returns the moment `_idle` is true. If
something still holds it — a delegation that refuses to stop, a background unit — force at 555 s
(`force_at_s`) cuts it and the stop reserve of 45 s carries the process to the 600 s deadline. The
window is deliberately not "extra budget": nothing new is admitted into it, so it can only shrink.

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

  **Refire rule (I5).** r1 is right that the current gate is unsafe: `CRON_SHUTDOWN_RE` matches a
  bare `interrupted` (`hermes_cli/boot_recovery.py:34`), and a job whose outward `deliver` was cut
  after a partial send is refired, so it can deliver twice. The rule this plan adopts:
  1. Narrow `CRON_SHUTDOWN_RE` to the shutdown-specific strings only (`gateway shutdown`, `killed
     the job's tool subprocess`) — a bare `interrupted` no longer qualifies.
  2. A casualty is refired **only when its own delivery record proves nothing may have landed**:
     `last_delivery_unverified` empty (`cron/scheduler_delivery.py:1124-1132`), `last_delivery_error`
     empty (`cron/jobs.py:2434`), and no `attempting` row for that fire in the delivery ledger
     (`gateway/delivery_ledger.py:1-10`). If any of the three says a send may have gone out, the job
     is **reported, not refired** (`plan["skipped"][key] = "delivery may have landed"`), and the
     self-check line counts it.
  3. A refired job keeps its `deliver` target but the refire is marked in the job's own history so
     `hermes cron list` shows it was a restart refire, not a scheduled run.
* Delegations: `interrupt_all(resumable=True)` (`gateway/run_shutdown.py:1684-1694`) and the
  delegation auto-resume watcher (`gateway/run_auto_resume.py`) continues them after boot.
  **Policy: hold during phases 1–2, cut at force, resume after boot.** A delegation must never
  extend the deadline; today it holds `_idle` with no bound (code map (d)).

## 7. Phase 4 — resume, for all three kinds of work

> **Shipped in step 3** (`agent.restart_ordered`, default off) — see §13. The three changes below
> are implemented and pinned by `tests/hermes_cli/test_kanban_db_context.py` and
> `tests/gateway/test_restart_resume.py`; nothing here runs with the flag off.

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
contract). Under the ordered path, settle `unknown` admissions **only when all of these hold**:

* the row's `owner_epoch` (`persistence/authority/admissions.py:92-105`,
  `AdmissionRecord.owner_epoch`) is the epoch of the instance that stopped for this restart — the
  epoch is read from `persistence/authority/runtime.py:594` (`current_epoch`), and the stopping
  instance is the one whose pid appears in the admission's `owner_admitted`/admission row;
* **the stop is this restart** — and here r1's I4 applies: there is no "stop receipt" in the tree.
  The artifact this plan uses is the **`restart_id`** written to the restart journal (§10): one line
  at `request`, one at `force`/`boot-resume`, each carrying the same `restart_id`. The rule is that
  the admission is settled only when its `owner_epoch` matches the stopping instance **and** a
  `force` (or `boot-resume`) journal line with that `restart_id` exists inside the lookback window.
  If the journal file is missing or has no such line, nothing is settled. (The journal is a new file
  this plan adds; until it exists, the settlement step does nothing — that is the safe default, and
  it is why the journal is in implementation step 2, §13.)
* the marker is fresh (inside `_auto_continue_freshness_window`,
  `gateway/run.py:924-929` / `1017-1027`).

Settling writes the restart-resume note the existing path already builds
(`gateway/run_resume_evidence.py`, imported at `gateway/run.py:49` and embedded by
`build_resume_recovery_note` at `gateway/run.py:1060-1069`) and schedules one turn. Anything
older or unattributable stays paused for a human — the narrower rule is what makes this safe to
automate.

### 7.3 The overnight voice session (Ani's profile)

This is the case with no mechanism today, and it is not hypothetical: Ani runs
`voice.voice_chat_mode: sophon-live` on the default (multiplexed) gateway, and the live voice
registry is process-local by design — "a restart drops the microphone with it, and nothing can be
'still in voice mode' after a boot" (`gateway/active_voice.py:16-19`). An **idle** voice session has
no turn in `_running_agents`, so it gets no `resume_pending` marker, and after boot nobody speaks
again until Rick does.

r1's I3 is right on two counts: leases expire after 900 s idle (`gateway/active_voice.py:45`, RAN:
open a lease, advance 901 s, prune, 0 remain), so `snapshot()` at stop time is **empty** for an
overnight session; and "record the intent from live leases" therefore misses the exact case.

**Which process serves the endpoint.** `/api/audio/voice-live/session` is served by whichever
process mounts the dashboard app: the gateway mounts `hermes_cli.web_server.app` on first use
(`gateway/run_api.py:61-175`, `GatewayDashboardMount.ensure`) and that app includes the audio router
(`hermes_cli/web_server.py:841` → `hermes_cli/web_routers/audio.py:194`). For the default
multiplexed gateway that process **is** the gateway, so the registry in `gateway/active_voice.py`
lives and dies with the process that this restart stops. A standalone `hermes serve` is the same
shape for its own process. This is why the registry is not the answer and a durable record is.

*Change 1 — a durable last-voice-session record (not leases).* Add
`<hermes_home>/state/voice_last_session.json`, one entry per profile:
`{profile, session_key, session_id, platform: "local", last_voice_at, process_pid}`. It is stamped
by `active_voice.open_session` (`:100-114`) and `active_voice.touch_session` (`:117`) — the two
places that already know a live-voice turn happened — written through the same atomic
temp-replace as the other state files, and throttled to at most one write per 60 s per profile so a
talkative session does not rewrite the file every turn. `process_pid` names the process that served
it, so a boot can tell "this record is from the process that just stopped" from "from an older one".

*Change 2 — intent at stop, from that record.* In the shutdown path, before adapters tear down,
read `voice_last_session.json` and write `<hermes_home>/state/restart_resume_intent.json`:
`[{profile, session_key, session_id, platform: "local", voice: true, at, restart_id}]`, at most 4
entries, only for records whose `last_voice_at` is within
`agent.restart_voice_intent_max_age` (new key, default **43 200 s / 12 h** — long enough for an
overnight session, short enough that a record from last week cannot resurrect a dead conversation)
and whose `process_pid` is the stopping process (or is dead). Both bounds are stated here because
r1 asked for them.

*Change 3 — attach the resume note the normal way, then one turn.* The note is not invented: the
settlement calls `session_store.mark_resume_pending(session_key, "restart_interrupted")`
(`gateway/session_lifecycle.py:311-320`), which sets `resume_pending`, `resume_reason` and
`last_resume_marked_at`. That is exactly the state `run_turn_runner._prepare_turn_message` reads
(`gateway/run_turn_runner.py:1028-1043`) to prepend `build_resume_recovery_note`
(`gateway/run.py:1030-1069`) to the synthesized empty-text turn — the same mechanism chat resume
uses, so the voice case needs no new marker and no new note text. In `run_phased_boot_recovery`,
after adapters are up and before dispatch opens: for each intent entry, `mark_resume_pending`, then
schedule exactly one synthesized empty-text turn on that session through the LOCAL adapter (the
event shape `_schedule_resume_pending_sessions` uses, `gateway/run_startup.py:670-673`), with
`resume_reason: restart_interrupted`; delete the entry once claimed (idempotent by `restart_id`, so a
boot loop cannot stack turns). If the voice client has not reconnected yet, the turn still runs in
text mode and its output is stored in the session — when Rick reopens the voice window he reads it
and Ani is mid-conversation rather than mute. If a `[voice-live]` session is re-created first
(`hermes_cli/web_routers/audio.py:194-223`), call `_schedule_resume_pending_sessions` from that
endpoint so the still-pending turn is spoken instead.

*Change 4 — rewrite the contract test.* `tests/gateway/test_restart_resume.py:165` asserts voice
turns are untouched. Under the flag it must assert the opposite (one turn scheduled, idempotent,
deleted after claim), and keep the old assertion for flag-off.

## 8. Flags and configuration

| Key | Default | Meaning |
|-----|---------|---------|
| `agent.restart_ordered` | **false** | Master flag for this plan: ordered phases, bounded request completion, admission closure, resume sweep. Env `HERMES_RESTART_ORDERED`. **Shipped in step 1.** |
| `agent.restart_phased` | false (live: true) | Existing flag. Stays the prerequisite: `restart_ordered` implies the phased machinery; with `restart_ordered: false` and `restart_phased: true` the gateway behaves exactly as it does today. |
| `agent.restart_request_completion_cap` | 120 | Seconds one in-flight provider request may take after the pause is requested, counted from the call's own start and clamped by `restart_deadline_at`. Applied by the monitor's dynamic check, never through `resolve_stream_max_lifetime`. Env `HERMES_RESTART_REQUEST_COMPLETION_CAP`. **Shipped in step 1.** |
| `agent.restart_board_budget` | 360 | Phase 1 hard budget (unchanged default). |
| `agent.restart_sessions_budget` | 90 | Phase 2 budget, now actually enforced (default raised from 120 in step 1). |
| `agent.restart_hard_deadline` / `agent.restart_stop_reserve` | 600 / 45 | Unchanged; force at 555 s. |
| `agent.restart_voice_intent_max_age` | 43200 | Seconds a `voice_last_session.json` record may be old and still produce a resume intent. |

Rules:

* `load_phase_settings()` (`gateway/restart_phases.py:60-78`) returns settings when **either** flag is
  on, and stamps `settings.ordered`. Ordered-only behaviours read `settings.ordered`. Flag off =
  today's code path byte-for-byte, and the flag-off regression tests
  (`tests/gateway/test_restart_phased.py:160-244`) stay green.
* **Publish the mode, not just the phase (I1).** `_update_runtime_status`
  (`gateway/run.py:3486-3503`) publishes `restart_phase` and `restart_deadline_at` whenever
  `_restart_phased` is on — which it is live (`~/.hermes/config.yaml:20`, RAN). Add a third field in
  the same dict (`:3496-3499`): `restart_ordered: bool(self._restart_phase_settings is not None and
  self._restart_phase_settings.ordered)`. It is published whenever the phase is published, so a
  reader never sees "phase without mode". Every agent-side change in this plan keys on
  `restart_ordered`, not on "a phase exists":
  * `agent/restart_soft_stop.py` gains `restart_record()` returning `(phase, deadline_at, ordered)`
    from one read of `gateway_state.json`; `pause_requested` (`kanban_restart_pause.py:26-36`) and
    the monitor's `_check_restart_pause` both require `ordered` and the §5 deadline bound.
  * With `restart_ordered: false`, checkpoints 3b/4 and the §5 freshness drop are inert: today's
    `restart_phased` behaviour (pause before the next call, pause after a response) is unchanged,
    which is what "flag off = today's code" means here.
* **Re-read the settings when a restart is requested**, not only at boot (`gateway/run_runtime_init.py:32-34`
  is the only reader today). In `request_restart` (`gateway/restart_when_idle.py:191-200`), before the
  wait task starts: `settings = load_phase_settings()`, then assign **both**
  `runner._restart_phase_settings = settings` **and**
  `runner._restart_phased = settings is not None`. r1's I1 second half is exactly this: `await_idle`
  branches on `runner._restart_phased` (`restart_when_idle.py:108`) and `_update_runtime_status`
  gates the publication on it (`run.py:3493`), so updating only the settings object would leave a
  config edit with no effect until the next boot — and rollback would cost a restart.
* Every new key ships with this page updated and `hermes_cli/config_defaults.py` entry, or
  `tests/ci/test_docs_drift.py` fails the PR (repo rule: a new config key ships with its docs).

## 9. Tests

Existing suites are extended, not replaced. New files are named.

| Test | File | What it pins |
|------|------|--------------|
| Pause at the retry boundary | `tests/agent/test_kanban_restart_pause.py` | A failing provider attempt under a published **ordered** phase does **not** start attempt 2; the card is parked with the pause exit reason. Also: with `restart_ordered` false and `restart_phased` true, attempt 2 **does** start (flag-off is today's code). |
| Dynamic pause deadline aborts one call | `tests/agent/test_kanban_restart_pause.py` | `restart_request_completion_cap=2` with a provider that accepts and never responds: the monitor's check cuts the stream at ~2 s, `_request_cancelled` is set, `_abandon_error` is a `RestartPauseError`, `_handle_stream_error` returns False, and no second connection is opened. Parameterised over `base_url` loopback **and** a remote-looking URL to prove the cap is not floored at 180 s / 900 s. |
| **Cancelled attempt raises `RestartPauseError` out of `run()` (K3)** | `tests/agent/test_kanban_restart_pause.py` | The unit test r2 asked for, asserting the **fixed** contract (not today's defect): drive a cancelled attempt through `_StreamingCall.run()` with `_request_cancelled = True` **and** `_abandon_error = RestartPauseError(...)` (the monitor's pause shape) and assert `run()` **raises `RestartPauseError`** and never returns `None`. Repeat with visible text delivered (`deltas_were_sent`/`_current_streamed_assistant_text` set) and assert the raise still happens — the pause **bypasses** `_partial_stream_stub`. Repeat with `_request_cancelled` set but **no** `_abandon_error`, asserting `run()` does **not** raise a pause error (it returns `None`) — that documents why the plain cancel is insufficient, so a future refactor that drops `_abandon_error` fails here rather than silently reopening the turn-level retry. Also assert `_forget_invisible_deltas` was not run for the pause (delivery tracking untouched). |
| Pause-typed error is never retried | `tests/agent/test_kanban_restart_pause.py` | `RestartPauseError` **set into `result["error"]` and returned** at the top of `_call`'s loop opens no attempt 2, is not classified transient, and reaches the turn-level checkpoint 3 (the turn exits `kanban_restart_pause`). A `RestartPauseError` passed **into** `_handle_stream_error` is also refused (returns False, `result["error"]` set), so it never falls into the `StreamLifetimeExceeded` transient branch at `chat_completion_helpers.py:3505`. |
| Handoff names abandoned tool calls | `tests/agent/test_kanban_restart_pause.py` | `build_handoff` includes tool names + arg digest from the dropped response, and the reworded disk claim (M3). |
| Straggler park keeps the worker's handoff | `tests/gateway/test_restart_phased.py` | An existing `[handoff]` comment from the current run (`created_at >= task_runs.started_at`) is preserved (one line appended) rather than replaced by `TIMEOUT_HANDOFF`. |
| Park happens before `sessions` is published | `tests/gateway/test_restart_phased.py` | Ordering assertion on the tick's side effects; also asserts the WARNING tripwire when a run is live at publish. |
| Sessions budget is honoured | `tests/gateway/test_restart_phased.py` | Enters `sessions` at 360 s with a live worker, reaches `force` at 450 s, not 555 s. |
| Stale phase is ignored past its deadline | `tests/agent/test_kanban_restart_pause.py` | Phase `board` + `restart_deadline_at` 10 minutes in the past ⇒ no pause fires; the same record with a live deadline ⇒ pause fires. This replaces rev 1's "stale file is fine" test and is the §5 bound. |
| `restart_ordered` gates the agent side | `tests/gateway/test_restart_phased.py` | `restart_phased: true, restart_ordered: false` publishes `restart_ordered: false` next to the phase, and a worker under that record pauses only at the pre-existing checkpoints (today's behaviour). |
| Request-time re-read flips both fields | `tests/gateway/test_restart_phased.py` | Editing config between boot and `request_restart` sets `runner._restart_phase_settings` **and** `runner._restart_phased`; rollback without a restart works. |
| Detached/foreign worker is counted, not parked (I7) | `tests/gateway/test_restart_phased.py` | A `running` card whose `worker_pid` is alive but not owned keeps `live_kanban_runs` non-zero, so `sessions` is not published early; at the budget the card is **still `running` with its `worker_pid` intact** (asserted), no `interrupted` event was written for it, and the `restart: foreign worker <pid> … left running` log line was emitted. Then a simulated boot (`plan_board`) reports it as `left_alone` and the dispatcher spawns nothing beside it. Owned pids are parked and signalled in the same test. |
| Cron does not admit during a phased wait | `tests/cron/test_restart_dispatch_gate.py` (new) | `can_dispatch` is False while `restart_ordered` and a request is pending; a due one-shot keeps its grace and fires once after boot (`cron/dispatch_hold.py`); the gate is installed only for `InProcessCronScheduler` (asserted, so the scope limit of §4.1 is pinned rather than assumed). |
| Cron refire respects delivery evidence | `tests/gateway/test_restart_resume.py` | A casualty with `last_delivery_unverified` set (or an `attempting` ledger row) is **not** refired and is reported; one with empty delivery fields is refired. A bare `interrupted` error text is no longer a shutdown match. |
| Delegation spawn refused during wind-down | `tests/agent/subagents/test_spawn_gate.py` (new) | Spawn returns a clear refusal; `list/steer/stop` still work. |
| Handoff is not truncated for the respawned worker | `tests/hermes_cli/test_kanban_db_context.py` (new) | A 12 816-char `[handoff]` renders ≥ 8 KB in `build_worker_context`, and outside the newest-30 window. |
| `handoff_missing` is repaired, not just reported | `tests/gateway/test_restart_resume.py` | Boot writes `FORCE_HANDOFF` for a park whose comment failed; the count then reports zero. |
| Unknown admission is settled only for this restart | `tests/gateway/test_restart_resume.py` | Matching `owner_epoch` + a journal `force` line with this `restart_id` + fresh ⇒ one turn scheduled; foreign epoch, missing journal, or stale ⇒ left `unknown`. |
| Voice session gets exactly one turn after boot | `tests/gateway/test_restart_resume.py` (rewrite of `:165`) | A durable record 11 h old (no live lease) produces an intent, one synthesized turn, `mark_resume_pending` set so the recovery note is attached, entry deleted, second boot schedules nothing; a record 13 h old produces nothing. |
| **Kill a worker mid-request (the important one)** | `tests/gateway/test_restart_ordered_e2e.py` (new) | See the spec below. |
| Flag-off regression | `tests/gateway/test_restart_phased.py`, `tests/agent/test_kanban_restart_pause.py` | Every existing flag-off assertion stays green, unchanged. |

### 9.1 The kill-mid-request e2e — what it must prove (K2)

Rev 1's version asserted an end state that the **existing** straggler park also produces, so it
passed with the mechanism broken. This is the replacement spec.

*Budgets:* `restart_board_budget: 30`, `restart_sessions_budget: 5`, `restart_hard_deadline: 120`,
`restart_stop_reserve: 15`, `restart_request_completion_cap: 2`, `restart_ordered: true`.
The point of 30 s vs 2 s is that a park **before** `board_s` can only come from the worker's own
pause; a straggler park cannot happen before 30 s.

*Fixture:* a real `agent.managed_worker` subprocess (a card on a scratch board) whose provider is a
loopback `socketserver` handler that reads the request and never answers. The handler counts
accepted connections.

*Assertions, all required:*
1. **The park came from the worker, not the gateway.** The card's newest `[handoff]` body starts
   with `Paused for a gateway restart` — the literal prefix `build_handoff` produces
   (`agent/kanban_restart_pause.py:64-68`) — and is **neither** `TIMEOUT_HANDOFF` nor
   `FORCE_HANDOFF` (`gateway/restart_phases.py:129-136`). A body containing "did not reach a safe
   point within the board budget" fails the test.
2. **The park reason is the worker's.** `task_runs.metadata`/the `interrupted` event payload has
   `reason == "worker pause for gateway restart"` (`kanban_restart_pause.py:92`), not
   `"gateway restart"` (the straggler park's reason, `restart_phases.py:124`).
3. **The turn exited for the pause.** The run's recorded exit is `kanban_restart_pause`
   (`kanban_restart_pause.py:23`), read from the run's error text / the worker's log line, and
   `consecutive_failures` is unchanged.
4. **It happened before `board_s`.** Park timestamp minus the restart anchor < 30 s (asserted with
   a generous upper bound, e.g. < 20 s, so a loaded box does not flake).
5. **Exactly one connection reached the fake server.** `handler.accepted == 1`. Two or more proves a
   stream retry or a turn retry happened — which is precisely what checkpoint 4's `_abandon_error`
   plus `_request_cancelled` and checkpoint 3b's set-and-return error exist to prevent. Under rev 2's
   design this assertion failed: the cancel left no error, `run()` returned `None`, and
   `retry_invalid_response` opened a second connection (r2 K3).
6. The gateway then reaches `force` and stops without any external signal, and after a simulated boot
   the card is `ready` and a second run starts.
7. SIGKILL variant, unchanged: kill -9 the worker while the request is in flight, run boot recovery,
   assert the card is reclaimed and respawned and no `handoff_missing` survives.

*Why a loopback fake provider does not weaken the test (and would have broken rev 1's).*
`is_local_server` is true for a loopback base URL (`agent/process_transport.py:15-20`), so the stream
stale ceiling is 900 s (`chat_completion_helpers.py:624-636`) and `resolve_stream_max_lifetime` would
floor any configured cap at 900 s (RAN). With rev 1's design the 2 s cap could never fire and the
test would end in a straggler park at 30 s — passing while the feature was broken. Under this
revision the cap is computed by the monitor itself and never touches the resolver, so the 2 s cap
fires on a loopback provider exactly as it would on a remote one; assertion 5 (one connection) is the
second, independent proof that the kill was not retried.

*What still cannot be faked:* a real clock. The test asserts ordering and counts, not exact seconds,
so it cannot flake on a loaded box; the 2 s cap and the 30 s board make the two paths distinguishable
without a fake clock reaching into a real subprocess.

## 10. Observability: the drain journal

The trace's biggest evidence gap was that no mid-drain state survived — `gateway_state.json` is a
single slot, and the only unit enumeration was the request line at 11:47:31. Add
`<hermes_home>/state/restart_journal.jsonl`: one append-only line per tick and per event
(`request`, `phase`, `park`, `signal`, `force`, `boot-resume`), holding ids and counts only — phase,
elapsed, `live_kanban_runs`, parked `board/task` ids, managed-unit count, cron/delegation counts,
`restart_id`. Rotate at 1 MB, keep two files. This is what makes the rollout (§11) measurable and
what would have named the 2026-12-03 holder in one line instead of a forensic pass.

`restart_id` is not decoration: it is the artifact §7.2 uses in place of r1's non-existent "stop
receipt" (I4). The `request` line mints it, `force` and `boot-resume` repeat it, and an `unknown`
admission is settled only against a line with that id.

**Shipped in step 2.** `gateway/restart_journal.py` writes `<hermes_home>/state/restart_journal.jsonl`
(the launch root, so a gateway in any profile home and the boot sweep read one file), rotating at
1 MB into `restart_journal.1.jsonl` (two files kept). Lines: `request` (mints the id, once per
request), `phase` (one per published ordered tick, carrying `elapsed_s`, `live_kanban_runs`),
`hold` (once per restart per foreign-worker count: the reason phase 1 ran to its budget),
`park`/`signal` (board/task ids, pids), `force` (at the stop) and `boot-resume` (the boot sweep,
repeating the stopped restart's id). Every write is best-effort — a journal failure never holds or
fails a restart — and the whole module is called only under `agent.restart_ordered`, so a flag-off
gateway writes no file at all.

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
   state, and the request-time re-read (§8) means no boot is needed for the rollback to take effect.
   If the ordered path itself is broken in a way that blocks a restart, the existing
   `force_restart` (`gateway/restart_when_idle.py:292`) still stops the process — the plan adds no
   new way to *prevent* a stop.

No gateway restart is performed by this card. Rollout steps 2–4 belong to whoever owns the host.

## 12. Gap ledger — every finding, and where it is answered

Trace (`t_1aff23bb`), code map (`t_ec8fd94c`), review r1 (`t_cb8fbeb0`, comment 8996) and review r2
(`t_cb8fbeb0`, comment 9067). "Deferred" means deliberately out of this plan, with the reason.

| # | Finding | Disposition |
|---|---------|-------------|
| T1 | Cue never delivered: zero tool batches for 3h27m | §4.2 — pause is code-driven at checkpoints 1–4 plus 3b and the codex retry boundary, not message-driven |
| T2 | Cue is a module-global one-shot (`_cue_sent`, `tools/kanban_tools.py:681`) | Deferred: irrelevant under the ordered path; the flag-off path keeps today's behaviour and a separate card can harden it if flag-off must live on |
| T3 | 1800 s wedge escape defeated by activity heartbeats (`agent/stream_diag.py:169`, `agent/activity_tracking.py:74-84`) | §4.2/§6 — the ordered path never relies on idle heuristics; the deadline is absolute, and a retrying worker is not treated as progress (its request ends at the dynamic pause deadline) |
| T4 | Admission open during the drain (didi cron started 12:00:11) | §4.1 — cron and delegation spawn gates, with the in-process-only scope stated |
| T5 | Parking sweep raised `float - NoneType` (`gateway.log:23621`) | Already fixed in `main-rick`: `_StopContext.elapsed` returns 0.0 before `started_at` (`gateway/run_shutdown.py:205-207`, test `test_restart_phased.py:139`). The ordered path keeps that test; no further change |
| T6 | No mid-drain state snapshot survives | §10 — drain journal (and the `restart_id` §7.2 depends on) |
| T7 | The SIGTERM's origin process is unrecorded | Deferred (forensic, not ordering): the ordered path stops itself at the deadline, so an external SIGTERM is no longer on the critical path. Journal records the force event |
| T8 | Non-phased shutdown park writes no handoff | Deferred by design: the flag-off path stays byte-identical. Ordered path always writes one (§4.3) |
| T9 | Handoff truncated to 2 KB in the respawned worker's context | §7.1.1 |
| C1 | Policy doc `gateway-restart.md` contradicts the code in 9 places; lives in `ricks-policies` | Deferred to that repo (different repository, outside this card). The implementing PR must update it in the same change; tracked as a follow-up card |
| C2 | `restart_sessions_budget` inert; a live run spent 478 s in it | §6.1 |
| C3 | Status stale after 120 s disables worker pause / chat soft stop | §5 — a published phase is honoured only while `restart_deadline_at` is live; the 120 s `updated_at` TTL is no longer the gate |
| C4 | `live_kanban_runs` counts only runs this pid owns; the phase ends on board rows, not process exits | §3 + §4.4.2/4 — counted across every live board by live worker pid, owned or not (r1 I6) |
| C5 | Board phase can publish `sessions` before the park runs, in the same tick | §4.4.1 |
| C6 | A forced handoff overwrites a handoff the worker already wrote | §4.3 |
| C7 | `handoff_missing` is only reported | §7.1.2 |
| C8 | Local voice sessions are deliberately left `unknown` / untouched | §7.3 (and the contract test rewrite) |
| C9 | Delegations and cron hold the wait with no bound (non-phased) | §6.3 — not part of the ordered gates; cut at force and resumed/refired |
| **C10** | Request cap frozen at monitor start, floored at the stale timeout (180 s / 900 s) | §4.2.4 — dynamic check in `_poll_until_done`, bypassing `resolve_stream_max_lifetime` (r1 K1) |
| **C11** | A lifetime kill is retried by the inner `_call` stream-retry loop before any turn-level checkpoint | §4.2.4 (`_request_cancelled` before the abort) + §4.2 checkpoint 3b (`RestartPauseError` set into `result["error"]` and never retried) (r1 K1; corrected in r3, see C15) |
| **C12** | Voice leases expire after 900 s idle, so an overnight session writes no intent | §7.3 — durable last-voice-session record with a stated age bound (r1 I3) |
| **C13** | Cron refire matches a bare `interrupted`, so a partial outward send can deliver twice | §6.3 refire rule + narrowed regex (r1 I5) |
| **C14** | Detached workers outlive the gateway; `count_owned_runs` skips them | §3 clause 2, §4.4.4 — counted for phase 1 (r1 I6) |
| **C15** | A monitor cancel leaves no error behind: `_handle_stream_error` returns False on `_request_cancelled` without setting `result["error"]` (`chat_completion_helpers.py:3501-3503`), so `run()` returns `None`, `validate_response_shape` rejects it and `retry_invalid_response` opens a turn-level retry or an eager fallback — checkpoint 3 never runs. Checkpoint 3b as a raise at the loop top is outside the inner `try`, so it dies on the worker thread (r2 K3) | §4.2.4 — the pause takes the `_abandon_error` channel (`run()` raises it at `:3891-3899`), bypasses `_partial_stream_stub`, and 3b sets `result["error"]` and returns; §9 has the unit test that pins it |
| **C16** | Parking a foreign worker clears `worker_pid` and sets the card `ready`; boot recovery's `left_alone` covers only `status='running'`, so the dispatcher respawns a second worker beside the wedged one (r2 I7) | §4.4 Change 4 — foreign cards are counted and left `running`, never parked; §3 clause 2 and §5's tripwire follow the same rule |
| A1 | The provider hangs themselves (3611 s and repeated stream drops against `spark-box:deepseek-flash`) | Deferred: a provider/runtime problem, not a restart-ordering one. The plan bounds its *consequence* for a restart only |
| A2 | Chat turns wedged in a provider call cannot soft-stop | §5 — same dynamic pause deadline as workers, consumed as a soft stop |
| **A3** | A single in-flight codex Responses attempt has no lifetime monitor, so only its retry boundary is bounded | §4.2 item 5 — excluded explicitly; ended by the board budget's straggler park. Adding a per-attempt clock to `codex_runtime.py` is a separate change and is not claimed here |

## 13. Order of implementation

Four PR-sized steps, each independently testable and each flag-gated:

1. **Reachability** — dynamic pause check in the monitor taking the `_abandon_error` channel,
   `RestartPauseError` at the `_call` retry boundary (set-and-return, and the codex retry boundary),
   `restart_ordered` publication + request-time re-read, pause-before-publish, sessions budget,
   deadline-bounded phase honouring, handoff content. (§4.2, §4.3, §4.4.1–3, §5, §6.1, §8)
2. **Admission closure and the journal** — cron and delegation gates (with the in-process scope
   stated), every-board worker counting, owned-only parking with foreign cards left `running`,
   `restart_journal.jsonl` + `restart_id`. (§4.1, §4.4.4, §10) The journal is in this step because
   §7.2's settlement depends on it. **Shipped in step 2** on `agent.restart_ordered`:
   `agent/restart_admission.py` (`restart_admission_closed(runner)` wired into the in-process cron
   gate and the `delegate_task` spawn; `admission_closed()` for the agent side),
   `hermes_cli/kanban_shutdown_park.py::count_live_runs` / `park_all_running`,
   `gateway/restart_journal.py`, and the §6.3 refire rule (`CRON_SHUTDOWN_NARROW_RE` plus the
   delivery-evidence check in `refire_cron_casualties(ordered=True)`).
3. **Resume** — handoff rendering + repair, unknown-admission settlement (against `restart_id`),
   durable voice record + boot turn. (§7) **Shipped in step 3** on `agent.restart_ordered`:
   `hermes_cli/kanban_db_context.py` lifts the newest `[handoff]` into its own 8 KB section outside
   the newest-30 window (`_ctx_comments`; the 2 KB cap stays for every other comment);
   `gateway/restart_resume.py::repair_handoff_missing` writes `FORCE_HANDOFF` for a park whose
   comment failed before `count_handoff_missing` counts it (ordered boot only; flag off still only
   reports); `unknown_admission_eligible` / `settle_unknown_admissions` settle a row only when its
   `owner_epoch` is the epoch the stopping process recorded on the journal's `force` line for THIS
   `restart_id` and that line is inside the auto-continue freshness window (`restart_phases.park_at_stop`
   now stamps `epoch=` on the force line; the phase tick's epoch-less `force` line is skipped, since
   only the stop's line can settle a row); `gateway/active_voice.py` adds the durable
   `state/voice_last_session.json` record stamped by `open_session`/`touch_session` (throttled per
   profile), `write_resume_intent` captures it at the stop inside `agent.restart_voice_intent_max_age`
   (43 200 s), and `settle_resume_intent` marks `resume_pending` + schedules exactly one synthesized
   turn per intent entry through the same guards the canonical auto-resume applies (owner
   authorization, no running slot, no tripped restart-loop breaker), then deletes the entry
   (idempotent by `restart_id`). The audio endpoint's
   `POST /api/audio/voice-live/session` re-calls `_schedule_resume_pending_sessions` scoped to the
   LOCAL platform when a voice client reconnects, so a turn scheduled in text mode is spoken once
   the microphone is back.
   Both settlements run in `run_phased_boot_recovery` after adapters are up and before dispatch opens.
4. **Default flip + docs** — `restart_ordered` default true, policy-doc correction in
   `ricks-policies`, after three measured restarts. (§8, §11)

Steps 1–3 ship together behind the flag before any of them is enabled on the host: step 1 alone
makes the restart bounded, but without step 3 it would bound it by *losing* work.
