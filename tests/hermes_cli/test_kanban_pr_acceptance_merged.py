"""t_0a204f22: a MERGED PR must close its card, and a checker outage must not read as
a work defect or spend the card's retry budget.

Three shapes were observed live on 2026-12-06 (omni-pipeline#1158 merged as d22dbb89,
OminousApp#922 merged as 3cedf87d): ``classification=infra``, ``head_sha: null``,
``checks: []``. The GraphQL read asked for ``baseRef{branchProtectionRule{...}}``, which
the assignee's fine-grained PAT is FORBIDDEN on; gh exits non-zero on that one field
error, and the whole payload — head, state, merge commit — was discarded.

NOTE: several kanban test modules purge ``sys.modules['hermes_cli.*']`` mid-session, so
module-level imports here would bind a stale module object and the patch would miss the
gate. Every test therefore resolves its modules fresh via ``importlib``.
"""
from __future__ import annotations

import importlib
import json
import time

HEAD = "c98ae11c" + "a" * 32
MERGE = "d22dbb89" + "b" * 32


def _mods():
    """The CURRENT module objects (post any ``sys.modules`` purge by another test)."""
    kb = importlib.import_module("hermes_cli.kanban_db")
    kbc = importlib.import_module("hermes_cli.kanban_db_connect")
    acc = importlib.import_module("hermes_cli.kanban_pr_acceptance")
    store = importlib.import_module("hermes_cli.kanban_pr_acceptance_store")
    return kb, kbc, acc, store


def _receipt(conn, tid):
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance' "
        "ORDER BY created_at DESC, id DESC", (tid,)).fetchone()
    return json.loads(row[0]) if row else None


def _install(monkeypatch, state):
    """Patch the acceptance seam with a merged-PR responder, on the live modules."""
    kb, kbc, acc, store = _mods()

    def graphql(query, profile_home, *, tolerate_field_denial=False):
        pr = {"headRefOid": HEAD, "baseRefName": "main",
              "state": "MERGED" if state["merged"] else "OPEN",
              "merged": state["merged"], "mergeCommit": {"oid": MERGE},
              "reviewDecision": "APPROVED",
              "baseRef": {"branchProtectionRule": state.get("protection")}}
        payload = {"data": {"repository": {"pullRequest": pr}}}
        if state["denied"] and tolerate_field_denial:
            payload["errors"] = [{"type": "FORBIDDEN",
                                  "message": "Resource not accessible by personal access token",
                                  "path": ["repository", "pullRequest", "baseRef",
                                           "branchProtectionRule"]}]
        return payload

    def api(endpoint, *, query=None, paginate=False, profile_home=None):
        if endpoint == "graphql":
            return graphql(query, profile_home, tolerate_field_denial=False)
        if "/rules/branches/" in endpoint:
            return [[]]
        if "/pulls/" in endpoint and "/reviews" in endpoint:
            return [state.get("reviews", [])]
        if "/commits/" in endpoint and "/check-runs" not in endpoint and "/statuses" not in endpoint:
            return {"sha": endpoint.rsplit("/", 1)[-1]}
        if "/pulls/" in endpoint:
            return {"head": {"sha": HEAD}, "base": {"ref": "main"},
                    "state": "closed" if state["merged"] else "open",
                    "merged": state["merged"]}
        raise AssertionError(f"unexpected endpoint {endpoint}")

    monkeypatch.setattr(acc, "_api", api)
    monkeypatch.setattr(acc, "_graphql", graphql)
    # The store imported ``collect_acceptance`` by name; rebind it to the patched module's.
    monkeypatch.setattr(store, "collect_acceptance", acc.collect_acceptance)
    return kb, kbc, acc, store


def test_merged_pr_completes_with_merge_commit_as_terminal_evidence(monkeypatch):
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": True, "denied": True, "protection": None,
        "reviews": [{"id": 1, "user": {"login": "sinbros-reviewer[bot]"},
                     "state": "APPROVED", "commit_id": HEAD,
                     "submitted_at": "2026-12-05T10:07:48Z"}],
    })
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="merged", completion_contract="acme/repo")
        owner = kb.claim_task(conn, tid)
        assert owner is not None
        ok = kb.complete_task(
            conn, tid, result="merged", expected_run_id=owner.current_run_id,
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert ok, kb.get_task(conn, tid).last_failure_error
        assert kb.get_task(conn, tid).status == "done"
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is True
        assert receipt["classification"] == "merged"
        assert receipt["head_sha"] == HEAD
        assert receipt["merge_commit"] == MERGE
        assert receipt["merge_commit_verified"] is True
        assert receipt["approvals"] == [{
            "id": 1, "user": "sinbros-reviewer[bot]", "commit": HEAD,
            "at_head": True, "submitted_at": "2026-12-05T10:07:48Z",
        }]
        assert "merged" in receipt["detail"].lower()
        assert receipt.get("cause") is None  # ok receipts carry no cause


def test_merged_pr_completes_even_when_required_checks_are_configured(monkeypatch):
    """A merged PR has no head to demand check-runs for; required contexts recorded from a
    readable policy must not veto the merge."""
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": True, "denied": False, "reviews": [],
        "protection": {"requiredStatusChecks": [{"context": "php", "app": {"databaseId": 1}}]},
    })
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="merged-with-checks", completion_contract="acme/repo")
        assert kb.complete_task(
            conn, tid, result="merged",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status == "done"
        receipt = _receipt(conn, tid)
        assert receipt["classification"] == "merged"
        assert receipt["required"] == [{"context": "php", "app_id": 1}]


def test_open_pr_still_demands_required_check_evidence(monkeypatch):
    """The merged short-circuit must not loosen the gate for OPEN PRs."""
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": False, "denied": False, "reviews": [], "protection": None})
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="open", completion_contract="acme/repo")
        assert not kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is False
        assert receipt["cause"] == "work"
        assert "local-only contract" in receipt["detail"]


def test_checker_outage_is_cause_checker_and_does_not_burn_retry_budget(monkeypatch):
    """A read failure names the checker, not the work, and leaves ``consecutive_failures``
    and the run's protocol-violation streak untouched."""
    kb, kbc, acc, store = _mods()

    def api(endpoint, *, query=None, paginate=False, profile_home=None):
        raise OSError("gh: connection reset")
    monkeypatch.setattr(acc, "_api", api)
    monkeypatch.setattr(acc, "_graphql", api)
    monkeypatch.setattr(store, "collect_acceptance", acc.collect_acceptance)
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="outage", completion_contract="acme/repo")
        owner = kb.claim_task(conn, tid)
        run_id = owner.current_run_id
        assert not kb.complete_task(
            conn, tid, result="published", expected_run_id=run_id,
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        task = kb.get_task(conn, tid)
        assert task.status == "running"
        assert task.current_run_id == run_id
        assert (task.consecutive_failures or 0) == 0
        receipt = _receipt(conn, tid)
        assert receipt["classification"] == "infra"
        assert receipt["cause"] == "checker"
        assert "checker-side failure" in receipt["detail"]
        run = conn.execute("SELECT metadata FROM task_runs WHERE id=?", (run_id,)).fetchone()
        meta = json.loads(run[0])
        assert meta.get("infrastructure") is True
        assert meta.get("pr_acceptance_checker_failure") is True


def test_auth_outage_is_cause_checker(monkeypatch):
    _kb, _kbc, acc, _store = _mods()

    def graphql(query, profile_home, *, tolerate_field_denial=False):
        raise acc._GateAuthError("HTTP 403 on graphql acme/repo")

    def api(endpoint, *, query=None, paginate=False, profile_home=None):
        raise acc._GateAuthError("HTTP 403 on graphql acme/repo")
    monkeypatch.setattr(acc, "_api", api)
    monkeypatch.setattr(acc, "_graphql", graphql)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "auth"
    assert receipt["cause"] == "checker"


def test_respawn_guard_does_not_park_a_checker_failure_as_blocker_auth(monkeypatch, tmp_path):
    """The stamp names gh authentication; ``blocker_auth`` must not read that as the card's
    own quota wall and park it forever."""
    kb, kbc, _acc, _store = _mods()
    kbd = importlib.import_module("hermes_cli.kanban_db_dispatch")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(kb, "_resolve_rate_limit_cooldown_seconds", lambda: 0)
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="guard", completion_contract="acme/repo")
        owner = kb.claim_task(conn, tid)
        conn.execute(
            "UPDATE tasks SET last_failure_error=? WHERE id=?",
            ("PR acceptance infra: The acceptance checker could not read GitHub: the API read "
             "failed. Check gh authentication/API access and retry.", tid))
        conn.execute(
            "UPDATE task_runs SET outcome='crashed', status='crashed', ended_at=?, "
            "metadata=? WHERE id=?",
            (int(time.time()) - 10, json.dumps({}), owner.current_run_id))
        conn.commit()
        assert kbd.check_respawn_guard(conn, tid) is None


def test_merged_pr_without_merge_commit_is_missing_not_merged(monkeypatch):
    """No merge commit means nothing terminal to verify — refuse, do not fabricate."""
    _kb, _kbc, acc, _store = _mods()
    monkeypatch.setattr(acc, "_graphql", lambda q, h, tolerate_field_denial=False: {
        "data": {"repository": {"pullRequest": {
            "headRefOid": HEAD, "baseRefName": "main", "state": "MERGED", "merged": True,
            "mergeCommit": None, "reviewDecision": "APPROVED",
            "baseRef": {"branchProtectionRule": None}}}}})
    monkeypatch.setattr(acc, "_api", lambda endpoint, **kw: [[]] if "/rules/" in endpoint else {})
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False
    assert receipt["classification"] == "missing"
    assert receipt["cause"] == "work"


def test_merged_pr_completes_when_both_policy_reads_are_denied(monkeypatch):
    """t_f8543017: shipped work must close even though no lane token can read the policy.

    Live 2026-12-10 on omni-pipeline#1232 and #1236: the GraphQL ``branchProtectionRule``
    field is FORBIDDEN to every fine-grained PAT / App token, ``GET /branches/main/protection``
    answers 403 (repository administration), and ``/rules/branches/main`` 403s for a token
    without Administration read. The merged short-circuit must therefore run BEFORE any
    policy read — a merge already satisfied the policy, and demanding it back made finished
    cards unclosable in every lane (3 identical ``infra`` retries on cs#308 / oap#930).
    """
    _kb, _kbc, acc, _store = _mods()
    monkeypatch.setattr(acc, "_graphql", lambda q, h, tolerate_field_denial=False: {
        "data": {"repository": {"pullRequest": {
            "headRefOid": HEAD, "baseRefName": "main", "state": "MERGED", "merged": True,
            "mergeCommit": {"oid": MERGE}, "reviewDecision": "APPROVED",
            "baseRef": {"branchProtectionRule": None}}}},
        "errors": [{"type": "FORBIDDEN", "path": ["repository", "pullRequest", "baseRef",
                                                 "branchProtectionRule"]}]})

    def denied_api(endpoint, **kw):
        if "/rules/branches/" in endpoint:
            raise acc._GateAuthError(f"HTTP 403 on {endpoint.split('?')[0]}")
        if "/pulls/" in endpoint and "/reviews" in endpoint:
            return [[{"id": 9, "user": {"login": "sinbros-reviewer[bot]"},
                      "state": "APPROVED", "commit_id": HEAD,
                      "submitted_at": "2026-12-10T01:15:40Z"}]]
        if "/commits/" in endpoint:
            return {"sha": endpoint.rsplit("/", 1)[-1]}
        raise AssertionError(f"unexpected endpoint {endpoint}")

    monkeypatch.setattr(acc, "_api", denied_api)
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is True, receipt
    assert receipt["classification"] == "merged"
    assert receipt["merge_commit"] == MERGE
    assert receipt["merge_commit_verified"] is True
    assert [a["user"] for a in receipt["approvals"]] == ["sinbros-reviewer[bot]"]
    assert receipt.get("cause") is None


def test_open_pr_with_a_denied_policy_read_is_never_read_as_success(monkeypatch):
    """The reorder must not loosen OPEN PRs: a policy it cannot read still refuses."""
    _kb, _kbc, acc, _store = _mods()
    monkeypatch.setattr(acc, "_graphql", lambda q, h, tolerate_field_denial=False: {
        "data": {"repository": {"pullRequest": {
            "headRefOid": HEAD, "baseRefName": "main", "state": "OPEN", "merged": False,
            "mergeCommit": None, "reviewDecision": None,
            "baseRef": {"branchProtectionRule": None}}}},
        "errors": [{"type": "FORBIDDEN", "path": ["repository", "pullRequest", "baseRef",
                                                 "branchProtectionRule"]}]})
    monkeypatch.setattr(acc, "_api", lambda endpoint, **kw: [[]])
    receipt = acc.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is False
    assert receipt["classification"] == "infra"
    assert receipt["cause"] == "checker"

