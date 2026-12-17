"""Tests for board-owning GM orchestrator access to their own default_board.

Verifies that Rick's shop GMs (profiles whose config.yaml declares
``kanban.orchestrator_profile == <active_profile>`` and an explicit non-default,
non-didi ``kanban.default_board``) get full own-board Kanban tools
(``kanban_list``, ``kanban_unblock``, ``kanban_show``, ``kanban_create``,
``kanban_comment``, ``kanban_link``, ``kanban_claim_check``) even when woken
on a dispatched Kanban card on another board (e.g. ``standup``) or on their own
board, while preserving strict isolation:
  - Workers/reviewers, profiles without matching orchestrator_profile +
    default_board, and delegated children/descendants remain locked to their
    single pinned board with ``_check_kanban_orchestrator_mode() == False``.
  - ``didi``, ``default``, sibling shop boards (e.g. ``oap``), and ``standup``
    remain unreachable / refused.
  - Run-lifecycle tools (``kanban_complete``, ``kanban_block``, etc.) remain
    strictly locked to ``HERMES_KANBAN_TASK`` via ``_worker_guard``.
  - ``pin_first_board_resolution()`` still wins unconditionally for machine flows.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


def _write_profile_config(
    root: Path,
    profile: str,
    *,
    orchestrator_profile: str | None = None,
    default_board: str | None = None,
    with_kanban_toolset: bool = True,
) -> Path:
    prof_dir = root / "profiles" / profile
    prof_dir.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if with_kanban_toolset:
        lines.append("platform_toolsets:")
        lines.append("  cli: [kanban]")
    if orchestrator_profile is not None or default_board is not None:
        lines.append("kanban:")
        if orchestrator_profile is not None:
            lines.append(f"  orchestrator_profile: {orchestrator_profile!r}")
        if default_board is not None:
            lines.append(f"  default_board: {default_board!r}")
    (prof_dir / "config.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return prof_dir


def _setup_multi_board_env(monkeypatch, tmp_path: Path):
    """Create isolated root with boards standup, ms, oap, didi and profiles."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.config_store import ConfigStore
    import hermes_constants

    root = tmp_path / ".hermes"
    root.mkdir()
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    for key in (
        "HERMES_KANBAN_DB",
        "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_RUN_ID",
        "HERMES_KANBAN_CLAIM_LOCK",
        "HERMES_KANBAN_WORKSPACES_ROOT",
        "HERMES_KANBAN_ATTACHMENTS_ROOT",
        "HERMES_PROFILE",
        "HERMES_PROFILE_NAME",
        "HERMES_DELEGATED_CHILD_CONTEXT",
        "HERMES_SESSION_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    ConfigStore.clear_all_caches()
    kb._INITIALIZED_PATHS.clear()

    kb.init_db()
    for slug in ("standup", "ms", "oap", "didi"):
        kb.create_board(slug)

    # Seed cards on each board
    with kbc.connect_closing(board="standup") as conn:
        t_standup = kb.create_task(conn, title="MS Weekly Standup", assignee="gm-ms")
        kb.claim_task(conn, t_standup)
        standup_run_id = kb._current_run_id(conn, t_standup)
        t_blocked_standup = kb.create_task(conn, title="Other GM standup blocked", assignee="gm-oap")
        kb.block_task(conn, t_blocked_standup, reason="waiting")

    with kbc.connect_closing(board="ms") as conn:
        t_ms1 = kb.create_task(conn, title="MS ready card 1", assignee="ms-worker", branch_name="feat/ms-existing", workspace_kind="worktree")
        t_ms2 = kb.create_task(conn, title="MS ready card 2", assignee="ms-worker")
        t_blocked_ms = kb.create_task(conn, title="MS stuck card", assignee="ms-worker")
        kb.block_task(conn, t_blocked_ms, reason="needs gm")
        t_running_ms = kb.create_task(conn, title="MS active worker card", assignee="ms-worker")
        kb.claim_task(conn, t_running_ms)
        t_gm_ms = kb.create_task(conn, title="GM MS own review card", assignee="gm-ms")
        kb.claim_task(conn, t_gm_ms)
        gm_ms_run_id = kb._current_run_id(conn, t_gm_ms)

    with kbc.connect_closing(board="oap") as conn:
        t_oap1 = kb.create_task(conn, title="OAP private card", assignee="oap-worker")
        t_blocked_oap = kb.create_task(conn, title="OAP blocked card", assignee="oap-worker")
        kb.block_task(conn, t_blocked_oap, reason="waiting")

    with kbc.connect_closing(board="didi") as conn:
        t_didi1 = kb.create_task(conn, title="Didi private card", assignee="didi")
        t_blocked_didi = kb.create_task(conn, title="Didi blocked card", assignee="didi")
        kb.block_task(conn, t_blocked_didi, reason="private")

    gm_ms_dir = _write_profile_config(
        root, "gm-ms", orchestrator_profile="gm-ms", default_board="ms", with_kanban_toolset=True,
    )
    ms_worker_dir = _write_profile_config(
        root, "ms-worker", orchestrator_profile="", default_board=None, with_kanban_toolset=False,
    )
    didi_dir = _write_profile_config(
        root, "didi", orchestrator_profile="didi", default_board="didi", with_kanban_toolset=True,
    )

    return {
        "root": root,
        "gm_ms_dir": gm_ms_dir,
        "ms_worker_dir": ms_worker_dir,
        "didi_dir": didi_dir,
        "standup_db": kb.kanban_db_path(board="standup"),
        "ms_db": kb.kanban_db_path(board="ms"),
        "oap_db": kb.kanban_db_path(board="oap"),
        "didi_db": kb.kanban_db_path(board="didi"),
        "t_standup": t_standup,
        "standup_run_id": standup_run_id,
        "t_blocked_standup": t_blocked_standup,
        "t_ms1": t_ms1,
        "t_ms2": t_ms2,
        "t_blocked_ms": t_blocked_ms,
        "t_running_ms": t_running_ms,
        "t_gm_ms": t_gm_ms,
        "gm_ms_run_id": gm_ms_run_id,
        "t_oap1": t_oap1,
        "t_blocked_oap": t_blocked_oap,
        "t_didi1": t_didi1,
        "t_blocked_didi": t_blocked_didi,
    }


def _activate_worker(
    monkeypatch,
    *,
    profile_dir: Path,
    profile_name: str,
    board_db: Path,
    board_slug: str,
    task_id: str,
    run_id: int,
) -> None:
    import hermes_constants
    from hermes_cli.config_store import ConfigStore

    monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
    monkeypatch.setenv("HERMES_HOME", str(profile_dir))
    monkeypatch.setenv("HERMES_PROFILE", profile_name)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(board_db))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", board_slug)
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    ConfigStore.clear_all_caches()


def test_gm_on_standup_gets_full_own_board_tools(monkeypatch, tmp_path):
    """Board-owner GM woken on a standup card can inspect, list, create, comment,
    link, claim_check, and unblock on its own default_board ('ms'), while keeping
    its own standup card reachable via omitted board=."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    env = _setup_multi_board_env(monkeypatch, tmp_path)
    _activate_worker(
        monkeypatch,
        profile_dir=env["gm_ms_dir"],
        profile_name="gm-ms",
        board_db=env["standup_db"],
        board_slug="standup",
        task_id=env["t_standup"],
        run_id=env["standup_run_id"],
    )

    assert kb.own_board_orchestrator_slug() == "ms"
    assert kt._check_kanban_orchestrator_mode() is True
    assert kt._check_kanban_mode() is True

    # Board path resolution honors own default_board ('ms') even with HERMES_KANBAN_DB pinned to standup.
    assert kb.kanban_db_path(board="ms").resolve() == env["ms_db"].resolve()
    assert kb.kanban_db_path().resolve() == env["standup_db"].resolve()

    # kanban_show on omitted board still shows own standup task.
    standup_show = json.loads(kt._handle_show({}))
    assert standup_show["task"]["id"] == env["t_standup"]

    # kanban_show(board='ms') returns the ms card.
    ms_show = json.loads(kt._handle_show({"task_id": env["t_ms1"], "board": "ms"}))
    assert "error" not in ms_show, ms_show
    assert ms_show["task"]["id"] == env["t_ms1"]
    assert ms_show["task"]["title"] == "MS ready card 1"

    # kanban_list(board='ms') returns ms cards, not standup cards.
    ms_list = json.loads(kt._handle_list({"board": "ms"}))
    assert "error" not in ms_list, ms_list
    listed_ids = {t["id"] for t in ms_list["tasks"]}
    assert env["t_ms1"] in listed_ids
    assert env["t_blocked_ms"] in listed_ids
    assert env["t_standup"] not in listed_ids

    # kanban_create(board='ms') lands in ms/kanban.db, NOT standup/kanban.db.
    created = json.loads(kt._handle_create({
        "title": "MS follow-up from standup",
        "assignee": "ms-worker",
        "board": "ms",
    }))
    assert created.get("ok") is True, created
    new_tid = created["task_id"]
    with kbc.connect_closing(db_path=env["ms_db"]) as conn:
        row = kb.get_task(conn, new_tid)
        assert row is not None
        assert row.title == "MS follow-up from standup"
        assert row.created_by == "gm-ms"
    with kbc.connect_closing(db_path=env["standup_db"]) as conn:
        assert kb.get_task(conn, new_tid) is None

    # kanban_comment(board='ms') lands on ms/kanban.db.
    commented = json.loads(kt._handle_comment({
        "task_id": env["t_ms1"],
        "body": "prioritize after standup",
        "board": "ms",
    }))
    assert commented.get("ok") is True, commented
    with kbc.connect_closing(db_path=env["ms_db"]) as conn:
        comments = kb.list_comments(conn, env["t_ms1"])
        assert len(comments) == 1
        assert comments[0].author == "gm-ms"

    # kanban_link(board='ms') links cards on ms/kanban.db.
    linked = json.loads(kt._handle_link({
        "parent_id": env["t_ms1"],
        "child_id": env["t_ms2"],
        "board": "ms",
    }))
    assert linked.get("ok") is True, linked
    assert linked["gated"] is True

    # kanban_claim_check(board='ms') works both with omitted task_id and explicit task_id.
    cc_bare = json.loads(kt._handle_claim_check({
        "branch": "feat/ms-existing",
        "board": "ms",
        "check_github": False,
    }))
    assert cc_bare.get("ok") is True, cc_bare
    assert cc_bare["verdict"] == "claimed"
    cc_explicit = json.loads(kt._handle_claim_check({
        "task_id": env["t_ms2"],
        "branch": "feat/ms-brand-new",
        "board": "ms",
        "check_github": False,
    }))
    assert cc_explicit.get("ok") is True, cc_explicit
    assert cc_explicit["verdict"] == "clear"

    # kanban_unblock(board='ms') unblocks a blocked card on ms, but refuses a running card.
    unblocked = json.loads(kt._handle_unblock({
        "task_id": env["t_blocked_ms"],
        "board": "ms",
    }))
    assert unblocked.get("ok") is True, unblocked
    assert unblocked["status"] == "ready"
    with kbc.connect_closing(db_path=env["ms_db"]) as conn:
        assert kb.get_task(conn, env["t_blocked_ms"]).status == "ready"

    running_unblock = json.loads(kt._handle_unblock({
        "task_id": env["t_running_ms"],
        "board": "ms",
    }))
    assert "error" in running_unblock, running_unblock


def test_gm_on_standup_is_isolated_from_all_other_boards_and_lifecycle_locked(monkeypatch, tmp_path):
    """Board-owner GM on standup cannot reach didi, oap, default, or orchestrate standup,
    cannot bypass pin_first_board_resolution, and cannot mutate foreign tasks via lifecycle tools."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    env = _setup_multi_board_env(monkeypatch, tmp_path)
    _activate_worker(
        monkeypatch,
        profile_dir=env["gm_ms_dir"],
        profile_name="gm-ms",
        board_db=env["standup_db"],
        board_slug="standup",
        task_id=env["t_standup"],
        run_id=env["standup_run_id"],
    )

    # Foreign board slugs stay pinned to HERMES_KANBAN_DB (standup).
    for foreign_board in ("didi", "oap", "default", "standup"):
        assert kb.kanban_db_path(board=foreign_board).resolve() == env["standup_db"].resolve()

    # Machine flows (pin_first_board_resolution) ALWAYS win, even for 'ms'.
    with kb.pin_first_board_resolution():
        assert kb.kanban_db_path(board="ms").resolve() == env["standup_db"].resolve()

    # kanban_show on didi / oap cannot read those boards.
    didi_show = json.loads(kt._handle_show({"task_id": env["t_didi1"], "board": "didi"}))
    assert "error" in didi_show, didi_show
    oap_show = json.loads(kt._handle_show({"task_id": env["t_oap1"], "board": "oap"}))
    assert "error" in oap_show, oap_show

    # kanban_list on any board other than own default_board ('ms') is refused.
    for bad_args in (
        {"board": "oap"},
        {"board": "didi"},
        {"board": "standup"},
        {"board": "default"},
        {},  # omitted while pinned to standup
    ):
        res = json.loads(kt._handle_list(bad_args))
        assert "error" in res, (bad_args, res)

    # kanban_unblock on standup / didi / oap / omitted-on-standup is refused and mutates nothing.
    for task_id, board_arg in (
        (env["t_blocked_standup"], "standup"),
        (env["t_blocked_standup"], None),
        (env["t_blocked_didi"], "didi"),
        (env["t_blocked_oap"], "oap"),
    ):
        args = {"task_id": task_id}
        if board_arg is not None:
            args["board"] = board_arg
        res = json.loads(kt._handle_unblock(args))
        assert "error" in res, (args, res)

    for db_path, tid in (
        (env["standup_db"], env["t_blocked_standup"]),
        (env["didi_db"], env["t_blocked_didi"]),
        (env["oap_db"], env["t_blocked_oap"]),
    ):
        with kbc.connect_closing(db_path=db_path) as conn:
            assert kb.get_task(conn, tid).status == "blocked"

    # Run-lifecycle tools stay strictly locked to HERMES_KANBAN_TASK via _worker_guard.
    for handler, payload in (
        (kt._handle_complete, {"task_id": env["t_ms1"], "board": "ms", "summary": "hijack"}),
        (kt._handle_block, {"task_id": env["t_ms1"], "board": "ms", "reason": "hijack"}),
        (kt._handle_schedule, {"task_id": env["t_ms1"], "board": "ms", "reason": "hijack"}),
        (kt._handle_park, {"task_id": env["t_ms1"], "board": "ms", "handoff": "hijack"}),
        (kt._handle_request_review, {"task_id": env["t_ms1"], "board": "ms", "summary": "hijack"}),
        (kt._handle_request_changes, {"task_id": env["t_ms1"], "board": "ms", "reason": "hijack"}),
    ):
        res = json.loads(handler(payload))
        assert "error" in res, (handler.__name__, res)
        assert "refusing to mutate" in res["error"], (handler.__name__, res)

    with kbc.connect_closing(db_path=env["ms_db"]) as conn:
        assert kb.get_task(conn, env["t_ms1"]).status == "ready"

    # GM can still complete its own standup task cleanly.
    own_complete = json.loads(kt._handle_complete({"summary": "standup completed"}))
    assert own_complete.get("ok") is True, own_complete
    with kbc.connect_closing(db_path=env["standup_db"]) as conn:
        assert kb.get_task(conn, env["t_standup"]).status == "done"


def test_gm_on_own_board_can_omit_board_for_list_and_unblock(monkeypatch, tmp_path):
    """When gm-ms is woken on a card on its OWN board ('ms'), omitting board=
    resolves to 'ms' so kanban_list() and kanban_unblock() work seamlessly,
    while explicit foreign boards and unblocking own active task remain refused."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    env = _setup_multi_board_env(monkeypatch, tmp_path)
    _activate_worker(
        monkeypatch,
        profile_dir=env["gm_ms_dir"],
        profile_name="gm-ms",
        board_db=env["ms_db"],
        board_slug="ms",
        task_id=env["t_gm_ms"],
        run_id=env["gm_ms_run_id"],
    )

    listed = json.loads(kt._handle_list({}))
    assert "error" not in listed, listed
    assert env["t_ms1"] in {t["id"] for t in listed["tasks"]}

    unblocked = json.loads(kt._handle_unblock({"task_id": env["t_blocked_ms"]}))
    assert unblocked.get("ok") is True, unblocked
    with kbc.connect_closing(db_path=env["ms_db"]) as conn:
        assert kb.get_task(conn, env["t_blocked_ms"]).status == "ready"

    # Cannot unblock its own active task even on own board.
    self_unblock = json.loads(kt._handle_unblock({"task_id": env["t_gm_ms"], "board": "ms"}))
    assert "error" in self_unblock, self_unblock

    # Explicit foreign board is still refused even when running on own board.
    assert "error" in json.loads(kt._handle_list({"board": "oap"}))
    assert "error" in json.loads(kt._handle_unblock({"task_id": env["t_blocked_oap"], "board": "oap"}))


def test_non_orchestrator_worker_and_disallowed_profiles_stay_pinned(monkeypatch, tmp_path):
    """ms-worker (empty orchestrator_profile), mismatched orchestrator_profile,
    didi profile, and default_board='default' all return None from
    own_board_orchestrator_slug() and stay strictly locked."""
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    env = _setup_multi_board_env(monkeypatch, tmp_path)
    _activate_worker(
        monkeypatch,
        profile_dir=env["ms_worker_dir"],
        profile_name="ms-worker",
        board_db=env["standup_db"],
        board_slug="standup",
        task_id=env["t_standup"],
        run_id=env["standup_run_id"],
    )

    assert kb.own_board_orchestrator_slug() is None
    assert kt._check_kanban_orchestrator_mode() is False
    assert kb.kanban_db_path(board="ms").resolve() == env["standup_db"].resolve()
    assert "error" in json.loads(kt._handle_list({"board": "ms"}))
    assert "error" in json.loads(kt._handle_unblock({"task_id": env["t_blocked_ms"], "board": "ms"}))

    # didi profile declaring orchestrator_profile=didi + default_board=didi MUST still be denied.
    _activate_worker(
        monkeypatch,
        profile_dir=env["didi_dir"],
        profile_name="didi",
        board_db=env["standup_db"],
        board_slug="standup",
        task_id=env["t_standup"],
        run_id=env["standup_run_id"],
    )
    assert kb.own_board_orchestrator_slug() is None
    assert kt._check_kanban_orchestrator_mode() is False
    assert kb.kanban_db_path(board="didi").resolve() == env["standup_db"].resolve()

    # Profile with default_board='default' MUST still be denied.
    bad_default_dir = _write_profile_config(
        env["root"], "gm-default", orchestrator_profile="gm-default", default_board="default",
    )
    _activate_worker(
        monkeypatch,
        profile_dir=bad_default_dir,
        profile_name="gm-default",
        board_db=env["standup_db"],
        board_slug="standup",
        task_id=env["t_standup"],
        run_id=env["standup_run_id"],
    )
    assert kb.own_board_orchestrator_slug() is None
    assert kt._check_kanban_orchestrator_mode() is False

    # Mismatched orchestrator_profile (e.g. worker copying gm-ms's config) MUST be denied.
    spoof_dir = _write_profile_config(
        env["root"], "ms-spoof", orchestrator_profile="gm-ms", default_board="ms",
    )
    _activate_worker(
        monkeypatch,
        profile_dir=spoof_dir,
        profile_name="ms-spoof",
        board_db=env["standup_db"],
        board_slug="standup",
        task_id=env["t_standup"],
        run_id=env["standup_run_id"],
    )
    assert kb.own_board_orchestrator_slug() is None
    assert kt._check_kanban_orchestrator_mode() is False


def test_delegated_child_of_gm_has_zero_escape(monkeypatch, tmp_path):
    """Both in-process delegated_child_context() and env-marked
    HERMES_DELEGATED_CHILD_CONTEXT=1 disable own_board_orchestrator_slug(),
    hide orchestrator tools, keep board='ms' pinned, and refuse mutations."""
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, delegated_child_context
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    env = _setup_multi_board_env(monkeypatch, tmp_path)
    _activate_worker(
        monkeypatch,
        profile_dir=env["gm_ms_dir"],
        profile_name="gm-ms",
        board_db=env["standup_db"],
        board_slug="standup",
        task_id=env["t_standup"],
        run_id=env["standup_run_id"],
    )

    # 1. In-process delegate_task child context.
    with delegated_child_context():
        assert kb.own_board_orchestrator_slug() is None
        assert kt._check_kanban_orchestrator_mode() is False
        assert kt._check_kanban_mode() is False
        assert kb.kanban_db_path(board="ms").resolve() == env["standup_db"].resolve()
        assert "error" in json.loads(kt._handle_list({"board": "ms"}))
        assert "error" in json.loads(kt._handle_unblock({"task_id": env["t_blocked_ms"], "board": "ms"}))
        assert "error" in json.loads(kt._handle_create({
            "title": "child escape", "assignee": "ms-worker", "board": "ms",
        }))

    # 2. Spawned descendant env marker (HERMES_DELEGATED_CHILD_CONTEXT=1).
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, "1")
    assert kb.own_board_orchestrator_slug() is None
    assert kt._check_kanban_orchestrator_mode() is False
    assert kt._check_kanban_mode() is False
    assert kb.kanban_db_path(board="ms").resolve() == env["standup_db"].resolve()
    assert "error" in json.loads(kt._handle_list({"board": "ms"}))
    assert "error" in json.loads(kt._handle_unblock({"task_id": env["t_blocked_ms"], "board": "ms"}))
    assert "error" in json.loads(kt._handle_create({
        "title": "descendant escape", "assignee": "ms-worker", "board": "ms",
    }))

    with kbc.connect_closing(db_path=env["ms_db"]) as conn:
        assert kb.get_task(conn, env["t_blocked_ms"]).status == "blocked"


def test_multiplexed_hermes_home_override_resolves_served_profile(monkeypatch, tmp_path):
    """Under a multiplexed gateway turn (set_hermes_home_override), active profile
    and config both come from the served profile rather than process HERMES_PROFILE."""
    from hermes_cli import kanban_db as kb
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    env = _setup_multi_board_env(monkeypatch, tmp_path)
    monkeypatch.setenv("HERMES_PROFILE", "ani")

    tok = set_hermes_home_override(str(env["gm_ms_dir"]))
    try:
        assert kb.own_board_orchestrator_slug() == "ms"
    finally:
        reset_hermes_home_override(tok)

    tok = set_hermes_home_override(str(env["ms_worker_dir"]))
    try:
        assert kb.own_board_orchestrator_slug() is None
    finally:
        reset_hermes_home_override(tok)
