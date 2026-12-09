"""``build_worker_context`` renders a restart handoff in full (§7.1.1, T9/C7).

The failure this pins: ``_CTX_MAX_COMMENT_BYTES`` was 2 KB for every comment, so the cs-worker's
12 816-char ``[handoff]`` reached the respawned worker as ~16 % of itself, silently, and a handoff
that fell outside the newest-30 window was not rendered at all.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="resume the build", assignee="worker")
        yield conn, tid
    finally:
        conn.close()


def _handoff_body(chars: int) -> str:
    """A realistic restart handoff of *chars* characters: numbered steps with detail."""
    head = "Paused for a gateway restart: slice 3 of the ordered-restart build.\n\n"
    line = "- step {n}: edit gateway/restart_resume.py and run the slice tests; the handoff must render in full.\n"
    body = head
    n = 0
    while len(body) < chars:
        body += line.format(n=n)
        n += 1
    return body[:chars]


def test_a_12816_char_handoff_renders_at_least_8_kb(board):
    """§9: the 12 816-char handoff the respawned worker must read renders >= 8 KB."""
    conn, tid = board
    body = _handoff_body(12816)
    assert len(body) == 12816
    kb.add_comment(conn, tid, author="worker", body=f"[handoff] {body}")

    ctx = kb.build_worker_context(conn, tid)
    assert "## Restart handoff" in ctx
    # The rendered handoff is its own section, not the 2 KB comment cap.
    section = ctx.split("## Restart handoff", 1)[1]
    rendered = section.split("## Comment thread", 1)[0]
    assert len(rendered) >= 8 * 1024
    assert "step 1:" in rendered  # the beginning survives, not just the tail
    assert "truncated" not in rendered or len(rendered) >= 8 * 1024


def test_a_handoff_outside_the_newest_30_window_still_renders(board):
    """§9: a handoff older than 30 comments is rendered (it is the whole reason for the context)."""
    conn, tid = board
    kb.add_comment(conn, tid, author="worker", body="[handoff] the run that a restart parked: step 7.")
    for i in range(40):
        kb.add_comment(conn, tid, author="mumu", body=f"comment {i}")

    ctx = kb.build_worker_context(conn, tid)
    assert "## Restart handoff" in ctx
    assert "the run that a restart parked: step 7." in ctx
    # The comment thread itself is still tail-capped at 30.
    assert "comment 39" in ctx and "comment 0" not in ctx.split("## Comment thread", 1)[1]


def test_the_newest_handoff_wins_and_is_not_repeated_in_the_thread(board):
    """One handoff section: the newest, and the thread skips that duplicate.

    An older ``[handoff]`` stays an ordinary comment in the thread (2 KB cap) — it is history, not
    the run this worker is continuing.
    """
    conn, tid = board
    kb.add_comment(conn, tid, author="worker", body="[handoff] first handoff, superseded.")
    kb.add_comment(conn, tid, author="worker", body="[handoff] newest handoff, this one counts.")
    kb.add_comment(conn, tid, author="worker", body="ordinary comment")

    ctx = kb.build_worker_context(conn, tid)
    assert ctx.count("## Restart handoff") == 1
    section = ctx.split("## Restart handoff", 1)[1].split("## Comment thread", 1)[0]
    assert "newest handoff, this one counts." in section
    assert "first handoff, superseded." not in section
    # Rendered once overall: the thread does not repeat the one the handoff section showed.
    assert ctx.count("newest handoff, this one counts.") == 1


def test_other_comments_keep_the_2_kb_cap(board):
    """§7.1.1: only the handoff gets the larger cap; every other comment keeps 2 KB."""
    conn, tid = board
    kb.add_comment(conn, tid, author="worker", body="[handoff] short handoff.")
    kb.add_comment(conn, tid, author="worker", body="x" * 5000)

    ctx = kb.build_worker_context(conn, tid)
    assert "[truncated, 2952 chars omitted]" in ctx


def test_a_12816_char_handoff_renders_at_least_8_kb_among_later_comments(board):
    """The realistic shape: a long handoff among 35 later comments still renders in full."""
    conn, tid = board
    body = _handoff_body(12816)
    kb.add_comment(conn, tid, author="worker", body=f"[handoff] {body}")
    for i in range(35):
        kb.add_comment(conn, tid, author="mumu", body=f"later comment {i} " + "y" * 200)

    ctx = kb.build_worker_context(conn, tid)
    section = ctx.split("## Restart handoff", 1)[1].split("## Comment thread", 1)[0]
    assert len(section) >= 8 * 1024
    assert "slice 3 of the ordered-restart build" in section
    assert "later comment 34" in ctx


def test_no_handoff_means_no_handoff_section(board):
    conn, tid = board
    kb.add_comment(conn, tid, author="worker", body="just a normal comment")
    ctx = kb.build_worker_context(conn, tid)
    assert "## Restart handoff" not in ctx
    assert "just a normal comment" in ctx


def test_the_handoff_is_the_most_recent_by_created_at_not_id_order(board):
    """Ordering by ``created_at`` (the column the park joins on), not insertion accident."""
    conn, tid = board
    now = int(time.time())
    conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
        (tid, "gateway", "[handoff] older park", now - 600))
    conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
        (tid, "gateway", "[handoff] newer park", now))
    conn.commit()

    ctx = kb.build_worker_context(conn, tid)
    section = ctx.split("## Restart handoff", 1)[1].split("## Comment thread", 1)[0]
    assert "newer park" in section and "older park" not in section
