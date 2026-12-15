"""Tests for deterministic experiment-lane worker WIP cap in kanban_create."""

from __future__ import annotations

import json
import pytest

from tools import kanban_tools


@pytest.fixture()
def gm_board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.setattr(kanban_tools, "_persisted_identity", lambda: "gm-ms")
    return tmp_path


def test_gm_exp_worker_wip_cap_blocks_third_exp_card_but_allows_fast_lane(gm_board):
    r1 = json.loads(
        kanban_tools._handle_create(
            {
                "title": "Build experiment 1",
                "assignee": "ms-worker",
                "idempotency_key": "exp:e1:build",
            }
        )
    )
    assert "error" not in r1, r1

    r2 = json.loads(
        kanban_tools._handle_create(
            {
                "title": "[EXP] Build experiment 2",
                "assignee": "ms-worker",
            }
        )
    )
    assert "error" not in r2, r2

    # 3rd exp: card MUST be rejected by deterministic cap=2
    r3 = json.loads(
        kanban_tools._handle_create(
            {
                "title": "Build experiment 3",
                "assignee": "ms-worker",
                "idempotency_key": "exp:e3:build",
            }
        )
    )
    assert "error" in r3
    assert "experiment worker WIP cap reached" in r3["error"]

    # Idempotent retry of existing exp:e1:build MUST still succeed
    r1_dup = json.loads(
        kanban_tools._handle_create(
            {
                "title": "Build experiment 1",
                "assignee": "ms-worker",
                "idempotency_key": "exp:e1:build",
            }
        )
    )
    assert "error" not in r1_dup, r1_dup
    assert r1_dup["task_id"] == r1["task_id"]

    # Fast-lane bug fix / Rick feature request (no exp: prefix) MUST NEVER be blocked
    r_fast = json.loads(
        kanban_tools._handle_create(
            {
                "title": "Fix urgent checkout bug",
                "assignee": "ms-worker",
            }
        )
    )
    assert "error" not in r_fast, r_fast
