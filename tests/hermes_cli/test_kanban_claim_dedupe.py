"""One change, one lane: a card must not act when another lane already holds its subject.

The measured failure (2026-11-05) was six cards and three PRs for one ``gate.yml`` edit. Every
lane reasoned correctly; none could see that another lane already held the work, because a
sandbox cannot see another lane's unmerged branch. These tests replay that sequence and pin the
two properties that make the fix safe:

* the second and third cards for the same change come out of filing gated behind the first,
  naming it, with no work refused; and
* cards touching different files still proceed untouched — the false-refusal guard.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_claims as kc_claims
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_CLAIM_DEDUPE", raising=False)
    kb.init_db()
    return home


def _create(**kw) -> str:
    with kbc.connect_closing() as conn:
        return kb.create_task(conn, **kw)


def _task(tid: str):
    with kbc.connect_closing() as conn:
        return kb.get_task(conn, tid)


def _events(tid: str) -> list:
    with kbc.connect_closing() as conn:
        return kb.list_events(conn, tid)


def _claim_conflict(tid: str) -> dict | None:
    hits = [e for e in _events(tid) if e.kind == "claim_conflict"]
    return hits[-1].payload if hits else None


# --- the replay ---------------------------------------------------------------------------

BUILD_TITLE = "gate.yml: the merge job defers to a run that cannot merge"
BUILD_BODY = (
    "`.github/workflows/gate.yml`, jobs `php`/`ui`/`merge approved head`.\n"
    "Fix the deferral predicate so the merge job only defers to a run that can merge.\n"
)
REVISION_BODY = (
    "The deferral fix on branch `ms/gate-defer-eligible-run` is incomplete: the template moved,"
    " `.github/workflows/gate.yml` did not.\n"
)


def test_replay_files_one_build_and_gates_the_other_two(kanban_home):
    """Three cards for one change: one runs, two wait on it by name."""
    first = _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    second = _create(title="REVISION: gate.yml deferral fix is template-only",
                     body=REVISION_BODY, assignee="ms-worker")
    third = _create(title="Apply gate.yml for ms/gate-defer-eligible-run and open the PR",
                    assignee="mumu")

    assert _task(first).status == "ready"
    with kbc.connect_closing() as conn:
        for later in (second, third):
            assert _task(later).status == "todo", f"{later} must not start beside {first}"
            assert first in kb.parent_ids(conn, later)
        payload = _claim_conflict(later)
        assert payload is not None
        assert first in payload["holders"]
        assert "already in flight" in payload["reason"]


def test_replay_review_card_still_files_once(kanban_home):
    """A review card for the same branch is a different lane: it files and runs."""
    build = _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    review = _create(title="REVIEW PR #849: gate defers only to a run that can merge",
                     body=REVISION_BODY, assignee="reviewer")
    assert _task(build).status == "ready"
    assert _task(review).status == "ready"
    assert _claim_conflict(review) is None


def test_second_review_card_for_the_same_branch_gates(kanban_home):
    """The pr-bridge filing a second review card for one branch is the duplicate to stop."""
    first = _create(title="Review PR #849: gate defers only to a run that can merge",
                    body=REVISION_BODY, assignee="reviewer")
    second = _create(title="Review PR #850 delta: gate deferral",
                     body=REVISION_BODY, assignee="reviewer")
    assert _task(first).status == "ready"
    assert _task(second).status == "todo"
    assert first in (_claim_conflict(second) or {}).get("holders", [])


# --- the false-refusal guard --------------------------------------------------------------

def test_two_cards_on_different_files_both_proceed(kanban_home):
    a = _create(title="Add retry to scripts/gate_helpers.sh", assignee="worker")
    b = _create(title="Fix tenancy config in config/tenancy.php", assignee="worker")
    assert (_task(a).status, _task(b).status) == ("ready", "ready")
    assert _claim_conflict(b) is None


def test_same_file_in_a_different_repo_both_proceed(kanban_home):
    """Every repo has a gate.yml; two repos' gate.yml are not one change."""
    oap = _create(title="OAP gate.yml: the merge job has no checkout", assignee="oap-worker")
    kiwii = _create(title="KiwiiDev gate.yml: derive the test host from config",
                    assignee="kiwii-worker")
    assert (_task(oap).status, _task(kiwii).status) == ("ready", "ready")


def test_overlap_allowed_keeps_a_parallel_change_to_one_file_ready(kanban_home):
    _create(title="Add bounded transport retry to gate.yml merge step", assignee="worker")
    second = _create(
        title="Add a second, unrelated assertion to gate.yml merge step",
        body="overlap: allowed\nThis is an independent change to the same job.\n",
        assignee="worker")
    assert _task(second).status == "ready"


def test_a_finished_card_holds_nothing(kanban_home):
    done = _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (done,))
        conn.commit()
    later = _create(title="Apply gate.yml for ms/gate-defer-eligible-run", assignee="mumu")
    assert _task(later).status == "ready"


def test_quoting_another_lane_is_not_a_claim(kanban_home):
    """Prose that names another lane's branch/file must not gate this card behind it."""
    _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    meta = _create(
        title="Stop duplicate lanes: a card must refuse to act when an open PR already covers "
              "its branch or files",
        body=("Measured: one gate.yml change produced six cards. t_581981a5 built the fix on "
              "ms/gate-defer-eligible-run and t_cd72d406 opened PR #849.\n"),
        assignee="mumu")
    assert _task(meta).status == "ready"
    assert _claim_conflict(meta) is None


def test_explicit_parent_is_the_documented_remedy(kanban_home):
    first = _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    second = _create(title="Apply gate.yml for ms/gate-defer-eligible-run", assignee="mumu",
                     parents=[first])
    assert _task(second).status == "todo"
    assert _claim_conflict(second) is None  # a deliberate dependency is not a collision


def test_dedupe_switch_off_restores_the_old_behaviour(kanban_home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_DEDUPE", "off")
    _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    second = _create(title="Apply gate.yml for ms/gate-defer-eligible-run", assignee="mumu")
    assert _task(second).status == "ready"


# --- claim extraction ---------------------------------------------------------------------

def test_extraction_reads_the_title_and_labelled_body_only():
    claims = kc_claims.extract_claims(
        "Apply gate.yml for ms/gate-defer-eligible-run",
        "- Branch: `ms/gate-defer-eligible-run`\nDiff: 3 files, `scripts/tests/test_x.py`\n"
        "Prose mentioning app/Foo.php and red/black fabric without a label.\n",
    )
    assert claims.branches == frozenset({"ms/gate-defer-eligible-run"})
    assert "gate.yml" in claims.files
    # A backticked single path in the body is structural; bare prose paths are not.
    assert "scripts/tests/test_x.py" in claims.files
    assert "app/Foo.php" not in claims.files


def test_generic_filenames_and_prose_slashes_are_not_claims():
    claims = kc_claims.extract_claims(
        "Update README.md and the red/black swatch", "see omni-pipeline.dev for the docs")
    assert claims.files == frozenset()   # README.md is ubiquitous, the rest is prose
    assert claims.branches == frozenset()


def test_card_role_splits_the_lanes():
    assert kc_claims.card_role("reviewer", "anything") == kc_claims.REVIEW
    assert kc_claims.card_role("ms-reviewer", "anything") == kc_claims.REVIEW
    assert kc_claims.card_role("mumu", "REVIEW PR #849: gate deferral") == kc_claims.REVIEW
    assert kc_claims.card_role("mumu", "SHIP open PR #850") == kc_claims.SHIP
    assert kc_claims.card_role("worker", "Add retry to gate.yml") == kc_claims.BUILD


# --- the acting-side preflight --------------------------------------------------------------

def test_claim_check_names_the_holder_and_declines_github_without_a_repo(kanban_home):
    first = _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    mine = _create(title="Apply gate.yml for ms/gate-defer-eligible-run", assignee="mumu",
                   body="no repo here")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert payload["board"][0]["task_id"] == first
    assert payload["github"]["checked"] is False
    assert "no repo" in payload["github"]["note"]


def test_claim_check_degrades_when_gh_is_missing(kanban_home, monkeypatch):
    _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    monkeypatch.setattr(kc_claims.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("gh")))
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, repo="Sin-Brothers-LLC/omni-pipeline",
                                        branch="ms/other-branch", check_github=True)
    assert payload["verdict"] == "clear"
    assert payload["github"] == {"checked": False, "repo": "Sin-Brothers-LLC/omni-pipeline",
                                 "note": "gh not installed here"}


def test_a_pr_on_the_same_file_but_another_branch_is_a_signal_not_a_verdict(kanban_home, monkeypatch):
    """JourneyController.php sits in three open PRs at any moment; that must not refuse work."""
    prs = [{"number": 840, "headRefName": "wt/t_57894799-care-sop", "url": "u840", "title": "t",
            "files": [{"path": "app/Http/Controllers/JourneyController.php"}]}]
    monkeypatch.setattr(kc_claims.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(prs)))
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(
            conn, repo="Sin-Brothers-LLC/omni-pipeline", role="build",
            files=["app/Http/Controllers/JourneyController.php"])
    assert payload["verdict"] == "overlapping"
    assert payload["github"]["matches"][0]["matched_by"] == "file"
    assert "confirm it is not the same change" in payload["reason"]


def test_a_pr_on_the_same_head_branch_is_a_stop(kanban_home, monkeypatch):
    prs = [{"number": 850, "headRefName": "ms/gate-defer-eligible-run", "url": "u850",
            "title": "t", "files": [{"path": ".github/workflows/gate.yml"}]}]
    monkeypatch.setattr(kc_claims.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(prs)))
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(
            conn, repo="Sin-Brothers-LLC/omni-pipeline", branch="ms/gate-defer-eligible-run")
    assert payload["verdict"] == "claimed"
    assert payload["board"] == []
    assert "PR #850" in payload["reason"]


# --- owning-PR maintenance admission ---------------------------------------------------------

OWNING_PR_URL = "https://github.com/Sin-Brothers-LLC/omni-pipeline/pull/1412"
OWNING_BRANCH = "ms/delivered-checkin-po-on-delivery"


def _owning_body(url: str = OWNING_PR_URL, branch: str = OWNING_BRANCH, extra: str = "") -> str:
    return (f"owning-pr: {url}\nrepo: Sin-Brothers-LLC/omni-pipeline\nbranch: {branch}\n{extra}")


def _pr(number: int, head: str = OWNING_BRANCH, url: str | None = None) -> dict:
    return {"number": number, "headRefName": head, "title": "t", "files": [],
            "url": url or f"https://github.com/Sin-Brothers-LLC/omni-pipeline/pull/{number}"}


def _stub_prs(monkeypatch, prs: list[dict]) -> None:
    monkeypatch.setattr(kc_claims.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(prs)))


def _raw_sibling_board(home: Path, slug: str, *, task_id: str = "t_competitor",
                       title: str = "Apply delivered checkin changes",
                       body: str = f"branch: {OWNING_BRANCH}",
                       branch_name: str = OWNING_BRANCH,
                       status: str = "running") -> Path:
    """A minimal named sibling board on disk (board.json + tasks DB), independent of kb."""
    board = home / "kanban" / "boards" / slug
    board.mkdir(parents=True)
    (board / "board.json").write_text(json.dumps({"slug": slug, "name": slug}), encoding="utf-8")
    db = board / "kanban.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, status TEXT, "
        "assignee TEXT, branch_name TEXT, created_at INTEGER, project_id TEXT)")
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, title, body, status, "ms-worker", branch_name, 1, None))
    conn.commit()
    conn.close()
    return db


def _assert_maintenance_denied(payload: dict, unknown_fragment: str) -> None:
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload
    refused = payload["maintenance_refused"]
    assert refused["unknown_boards"]
    assert any(unknown_fragment in entry for entry in refused["unknown_boards"])


def test_owning_pr_parser_reads_only_the_labelled_line():
    assert kc_claims.owning_pr(f"owning-pr: {OWNING_PR_URL}\n") == kc_claims.OwningPR(
        "Sin-Brothers-LLC/omni-pipeline", 1412)
    assert kc_claims.owning_pr("owning-pr: Sin-Brothers-LLC/omni-pipeline#1412\n") == \
        kc_claims.OwningPR("Sin-Brothers-LLC/omni-pipeline", 1412)
    # Prose quoting a PR URL is not a declaration.
    assert kc_claims.owning_pr(f"Continue EXISTING PR {OWNING_PR_URL} only.\n") is None
    # Conflicting declarations fail closed (no admission).
    assert kc_claims.owning_pr(
        "owning-pr: Sin-Brothers-LLC/omni-pipeline#1412\n"
        "owning-pr: Sin-Brothers-LLC/omni-pipeline#1413\n") is None
    assert kc_claims.owning_pr(None) is None


def test_owning_pr_maintenance_is_admitted_for_the_declared_open_pr(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")

    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "clear"
    assert payload["maintenance"]["admitted_pr"]["number"] == 1412
    assert payload["maintenance"]["admitted_pr"]["repo"] == "Sin-Brothers-LLC/omni-pipeline"
    assert "maintenance of owning PR #1412" in payload["reason"]


def test_mismatched_pr_number_is_not_admitted(kanban_home, monkeypatch):
    # Declared #1412 but the open PR on this branch is #1413.
    _stub_prs(monkeypatch, [_pr(1413)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload
    assert "PR #1413" in payload["reason"]


def test_mismatched_pr_head_branch_is_not_admitted(kanban_home, monkeypatch):
    # The declared #1412 is open, but its head is not the branch this card claims; the claimed
    # branch is held by a different PR, so the branch hit must still stop the card.
    _stub_prs(monkeypatch, [_pr(1412, head="ms/some-other-branch"), _pr(1413)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload


def test_mismatched_repo_is_not_admitted(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(
        title="Revise existing omni-pipeline PR #1412",
        body=_owning_body(url="https://github.com/Other-Org/other-repo/pull/1412"),
        assignee="ms-worker")
    # The card's resolved repo (explicit here) is NOT the repo in the owning-pr URL.
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(
            conn, task_id=mine, repo="Sin-Brothers-LLC/omni-pipeline")
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload


def test_second_pr_on_the_same_branch_is_not_admitted(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412), _pr(1413)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload
    assert "PR #1413" in payload["reason"]


def test_competing_open_build_card_on_the_same_board_still_blocks(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    _create(title="Apply delivered checkin changes", body=f"branch: {OWNING_BRANCH}",
            assignee="ms-worker")
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload
    assert payload["board"]


def test_cross_board_competing_build_card_still_blocks(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    kb.create_board("sibling")
    with kbc.connect_closing(board="sibling") as conn:
        kb.create_task(conn, title="Apply delivered checkin changes",
                       body=f"branch: {OWNING_BRANCH}", assignee="ms-worker")
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload
    assert payload["board"] == []  # the competing card lives on the sibling board


def test_owning_pr_without_a_declaration_keeps_today_verdict(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412",
                   body=f"branch: {OWNING_BRANCH}\nrepo: Sin-Brothers-LLC/omni-pipeline",
                   assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload


def test_owning_pr_needs_github_consultation_to_admit(kanban_home, monkeypatch):
    # check_github=False must never admit (no live identity proof): no ``maintenance`` record.
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine, check_github=False)
    assert "maintenance" not in payload
    assert payload["github"] is None
    # gh missing / unreachable also fails closed: no admission record.
    monkeypatch.setattr(kc_claims.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("gh")))
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert "maintenance" not in payload
    assert payload["github"]["checked"] is False


def test_conflicting_owning_pr_declarations_fail_closed(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(
        title="Revise existing omni-pipeline PR #1412",
        body=f"owning-pr: {OWNING_PR_URL}\nowning-pr: Sin-Brothers-LLC/omni-pipeline#1413\n"
             f"branch: {OWNING_BRANCH}\n",
        assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload


@pytest.mark.parametrize("declaration", [
    f"{OWNING_PR_URL} https://github.com/Sin-Brothers-LLC/omni-pipeline/pull/1413",
    f"https://not-github.invalid/?next={OWNING_PR_URL}",
    f"{OWNING_PR_URL}/",
    f"{OWNING_PR_URL}#fragment",
    f"{OWNING_PR_URL}?query=1",
    f"prefix {OWNING_PR_URL}",
    f"{OWNING_PR_URL} suffix",
    "http://github.com/Sin-Brothers-LLC/omni-pipeline/pull/1412",
    "Sin-Brothers-LLC/omni-pipeline#1413garbage",
    "",
])
def test_owning_pr_parser_rejects_inexact_declaration_values(declaration):
    assert kc_claims.owning_pr(f"owning-pr: {declaration}\n") is None


def test_owning_pr_parser_rejects_a_malformed_additional_declaration():
    # One valid line is not enough: a malformed second declaration makes the card ambiguous.
    assert kc_claims.owning_pr(
        f"owning-pr: {OWNING_PR_URL}\n"
        "owning-pr: Sin-Brothers-LLC/omni-pipeline#1413garbage\n") is None
    assert kc_claims.owning_pr(
        "owning-pr: Sin-Brothers-LLC/omni-pipeline#1413garbage\n"
        f"owning-pr: {OWNING_PR_URL}\n") is None
    # Exact backticked forms are still single identities.
    assert kc_claims.owning_pr(f"owning-pr: `{OWNING_PR_URL}`\n") == kc_claims.OwningPR(
        "Sin-Brothers-LLC/omni-pipeline", 1412)
    assert kc_claims.owning_pr(
        "owning-pr: `Sin-Brothers-LLC/omni-pipeline#1412`\n") == kc_claims.OwningPR(
        "Sin-Brothers-LLC/omni-pipeline", 1412)


@pytest.mark.parametrize("body", [
    _owning_body(url=f"{OWNING_PR_URL} https://github.com/Sin-Brothers-LLC/omni-pipeline/pull/1413"),
    _owning_body(url=f"https://not-github.invalid/?next={OWNING_PR_URL}"),
    _owning_body(url=OWNING_PR_URL,
                 extra="owning-pr: Sin-Brothers-LLC/omni-pipeline#1413garbage\n"),
    _owning_body(url=f"{OWNING_PR_URL}/"),
    _owning_body(url=f"prefix {OWNING_PR_URL}"),
    _owning_body(url=f"{OWNING_PR_URL} trailing"),
])
def test_malformed_or_contradictory_owning_pr_is_not_admitted(kanban_home, monkeypatch, body):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=body,
                   assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload


def test_short_form_owning_pr_is_admitted(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(
        title="Revise existing omni-pipeline PR #1412",
        body=f"owning-pr: Sin-Brothers-LLC/omni-pipeline#1412\n"
             f"repo: Sin-Brothers-LLC/omni-pipeline\nbranch: {OWNING_BRANCH}\n",
        assignee="ms-worker")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "clear"
    assert payload["maintenance"]["admitted_pr"]["number"] == 1412


def test_readable_sibling_board_without_a_competitor_still_admits(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    _raw_sibling_board(kanban_home, "sibling", task_id="t_other", title="Unrelated change",
                       body="branch: ms/other-branch", branch_name="ms/other-branch",
                       status="running")
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "clear"
    assert payload["maintenance"]["admitted_pr"]["number"] == 1412
    assert "maintenance_refused" not in payload


def test_cross_board_competitor_with_the_same_local_id_still_blocks(kanban_home, monkeypatch):
    # Board-qualified identity: a sibling card that happens to share this card's local id is a
    # DIFFERENT card and still competes.
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    _raw_sibling_board(kanban_home, "sibling", task_id=mine)
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    assert payload["verdict"] == "claimed"
    assert "maintenance" not in payload
    assert payload["board"] == []  # the competing card lives on the sibling board


def test_locked_sibling_board_denies_maintenance(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    db = _raw_sibling_board(kanban_home, "locked")
    locker = sqlite3.connect(db)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        with kbc.connect_closing() as conn:
            payload = kc_claims.claim_check(conn, task_id=mine)
    finally:
        locker.rollback()
        locker.close()
    _assert_maintenance_denied(payload, "locked")


def test_corrupt_sibling_board_denies_maintenance(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    board = kanban_home / "kanban" / "boards" / "corrupt"
    board.mkdir(parents=True)
    (board / "board.json").write_text(json.dumps({"slug": "corrupt", "name": "corrupt"}),
                                      encoding="utf-8")
    (board / "kanban.db").write_bytes(b"not a sqlite database" * 128)
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    _assert_maintenance_denied(payload, "corrupt")


def test_schema_incompatible_sibling_board_denies_maintenance(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    board = kanban_home / "kanban" / "boards" / "schema"
    board.mkdir(parents=True)
    (board / "board.json").write_text(json.dumps({"slug": "schema", "name": "schema"}),
                                      encoding="utf-8")
    conn = sqlite3.connect(board / "kanban.db")
    conn.execute("CREATE TABLE unrelated (x TEXT)")
    conn.commit()
    conn.close()
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    _assert_maintenance_denied(payload, "schema")


def test_inaccessible_sibling_board_denies_maintenance(kanban_home, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root ignores mode 000")
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    db = _raw_sibling_board(kanban_home, "inaccessible")
    db.chmod(0)
    try:
        with kbc.connect_closing() as conn:
            payload = kc_claims.claim_check(conn, task_id=mine)
    finally:
        db.chmod(0o600)
    _assert_maintenance_denied(payload, "inaccessible")


def test_disappearing_sibling_board_denies_maintenance(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")
    db = _raw_sibling_board(kanban_home, "vanishing")
    real_list_boards = kb.list_boards

    def list_then_vanish(*, include_archived: bool = True):
        result = real_list_boards(include_archived=include_archived)
        if db.exists():
            db.unlink()
        return result

    monkeypatch.setattr(kb, "list_boards", list_then_vanish)
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    _assert_maintenance_denied(payload, "vanishing")
    assert any("database file missing" in e for e in payload["maintenance_refused"]["unknown_boards"])


def test_unlistable_boards_deny_maintenance(kanban_home, monkeypatch):
    _stub_prs(monkeypatch, [_pr(1412)])
    mine = _create(title="Revise existing omni-pipeline PR #1412", body=_owning_body(),
                   assignee="ms-worker")

    def broken_list_boards(*, include_archived: bool = True):
        raise OSError("boards directory unreadable")

    monkeypatch.setattr(kb, "list_boards", broken_list_boards)
    with kbc.connect_closing() as conn:
        payload = kc_claims.claim_check(conn, task_id=mine)
    _assert_maintenance_denied(payload, "board list unreadable")


def test_open_prs_and_pr_conflicts_read_the_github_shape(monkeypatch):
    prs = [{"number": 850, "headRefName": "ms/gate-defer-eligible-run", "url": "u850",
            "title": "t", "files": [{"path": ".github/workflows/gate.yml"}]}]
    monkeypatch.setattr(kc_claims.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(prs)))
    got, note = kc_claims.open_prs("Sin-Brothers-LLC/omni-pipeline")
    assert note == "1 open" and got[0]["files"] == [".github/workflows/gate.yml"]
    by_branch = kc_claims.pr_conflicts(
        kc_claims.extract_claims("Apply gate.yml for ms/gate-defer-eligible-run"), got)
    assert by_branch and by_branch[0]["number"] == 850
    assert by_branch[0]["matched_by"] == "branch"
    by_file = kc_claims.pr_conflicts(kc_claims.extract_claims("gate.yml: deferral fix"), got)
    assert by_file[0]["matched_by"] == "file"


# --- CLI ------------------------------------------------------------------------------------

def test_cli_claim_check_exits_3_when_claimed_and_0_when_clear(kanban_home, monkeypatch, capsys):
    _create(title=BUILD_TITLE, body=BUILD_BODY, assignee="ms-worker")
    mine = _create(title="Apply gate.yml for ms/gate-defer-eligible-run", assignee="mumu")

    def run(argv):
        root = argparse.ArgumentParser(prog="hermes")
        kc.build_parser(root.add_subparsers())
        return kc._cmd_claim_check(root.parse_args(["kanban", "claim-check", *argv]))

    assert run([mine, "--no-github"]) == 3
    assert "claimed" in capsys.readouterr().out
    assert run(["--branch", "nothing/here", "--no-github"]) == 0


def test_reopened_build_card_admits_self_owned_branch_pr_and_denies_other_card(kanban_home, monkeypatch):
    """A reopened build card revising its OWN branch (`wt/<task_id>`) is admitted even without
    an `owning-pr:` line in its original body, while a different card or sibling conflict stays denied."""
    mine = _create(
        title="Optimize omni-pipeline gate.yml CI spend",
        body="Goal: cut Sin-Brothers-LLC/omni-pipeline `.github/workflows/gate.yml` CI minutes.",
        assignee="worker",
    )
    other = _create(
        title="Unrelated card touching other.php",
        body="Repo: Sin-Brothers-LLC/omni-pipeline",
        assignee="worker",
    )
    own_branch = f"wt/{mine}"
    _stub_prs(monkeypatch, [_pr(1525, head=own_branch)])

    with kbc.connect_closing() as conn:
        # 1. Reopened build card itself -> admitted via self-owned branch match
        p_self = kc_claims.claim_check(conn, task_id=mine, branch=own_branch)
        assert p_self["verdict"] == "clear", p_self
        assert p_self["maintenance"]["admitted_pr"]["number"] == 1525

        # 2. A DIFFERENT card trying to claim the same branch -> still claimed (refused)
        p_other = kc_claims.claim_check(conn, task_id=other, branch=own_branch)
        assert p_other["verdict"] == "claimed", p_other
        assert "maintenance" not in p_other

        # 3. Unreadable/corrupt sibling board -> fail-closed denies even self-owned admission
        bad_db = _raw_sibling_board(kanban_home, "broken")
        bad_db.write_bytes(b"not a sqlite db")
        p_corrupt = kc_claims.claim_check(conn, task_id=mine, branch=own_branch)
        assert p_corrupt["verdict"] == "claimed", p_corrupt
        assert "maintenance_refused" in p_corrupt
