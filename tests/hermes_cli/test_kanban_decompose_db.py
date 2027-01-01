"""Tests for decompose_triage_task — the DB-layer atomic fan-out
from the triage column. LLM-free by design.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_graph import decompose_triage_task
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _create_triage(conn, title="rough idea", body=None, assignee=None, tenant=None, repos=None):
    return kb.create_task(
        conn,
        title=title,
        body=body,
        assignee=assignee,
        tenant=tenant,
        repos=repos,
        triage=True,
    )


def test_decompose_records_audit_comment_and_event(kanban_home):
    with kbc.connect() as conn:
        tid = _create_triage(conn)
        child_ids = decompose_triage_task(
            conn,
            tid,
            root_assignee="orch",
            children=[{"title": "task A", "assignee": "researcher"}],
            author="alice",
        )
    assert child_ids is not None

    with kbc.connect() as conn:
        comments = kb.list_comments(conn, tid)
        events = kb.list_events(conn, tid)

    assert comments
    assert any(ev.kind == "decomposed" for ev in events)


def _repos_raw(conn, task_id):
    row = conn.execute("SELECT repos FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return row["repos"]


def test_decomposed_child_inherits_root_repos_grant(kanban_home):
    """A repo-granted triage root hands its grant to every decomposed child.

    Without inheritance the child row lands repos=NULL, which on a flexible
    per-card board dispatches fenced to HERMES_KANBAN_ALLOWED_REPOS=__none__
    so an isolated reviewer child can neither mount /repo nor mint a token.
    """
    with kbc.connect() as conn:
        tid = _create_triage(conn, repos=["omni-pipeline"])
        assert _repos_raw(conn, tid) == '["omni-pipeline"]'
        child_ids = decompose_triage_task(
            conn,
            tid,
            root_assignee="orch",
            children=[
                {"title": "task A", "assignee": "researcher"},
                {"title": "task B", "assignee": "reviewer", "parents": [0]},
            ],
            author="alice",
        )
    assert child_ids is not None

    with kbc.connect() as conn:
        for cid in child_ids:
            assert _repos_raw(conn, cid) == '["omni-pipeline"]'


def test_decomposed_child_repos_override_and_explicit_empty(kanban_home):
    """A child can name its own repos; an explicit [] is kept as zero repos."""
    with kbc.connect() as conn:
        tid = _create_triage(conn, repos=["omni-pipeline"])
        child_ids = decompose_triage_task(
            conn,
            tid,
            root_assignee="orch",
            children=[
                {"title": "own grant", "assignee": "worker", "repos": ["OminousApp"]},
                {"title": "no repos", "assignee": "worker", "repos": []},
            ],
            author="alice",
        )
        assert child_ids is not None
        assert _repos_raw(conn, child_ids[0]) == '["OminousApp"]'
        assert _repos_raw(conn, child_ids[1]) == "[]"


def test_decomposed_child_unset_root_repos_stays_null(kanban_home):
    """No root grant (board defaults) must not be turned into an empty grant."""
    with kbc.connect() as conn:
        tid = _create_triage(conn)
        child_ids = decompose_triage_task(
            conn,
            tid,
            root_assignee="orch",
            children=[{"title": "task A", "assignee": "researcher"}],
            author="alice",
        )
        assert child_ids is not None
        assert _repos_raw(conn, child_ids[0]) is None
