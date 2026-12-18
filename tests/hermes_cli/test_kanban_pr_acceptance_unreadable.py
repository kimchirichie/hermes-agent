"""t_cedd6cfe: an UNREADABLE branch-protection read must not freeze a shipped card.

Three states, not two. Live cost: OminousApp#936 was green and APPROVED at 58c16fd8,
merged as 8fd3f25f, deployed - and card t_8234393d sat refused for two days on
``classification: infra`` because the policy read was refused to the lane's App token.
A credential fault became a work stoppage.

The gate must:
  * unreadable policy + APPROVED head + all-green check-runs -> COMPLETE, with the
    unreadable state and its reason written onto the receipt (never silent);
  * unreadable policy + unapproved head -> still BLOCK;
  * readable-but-unsatisfied -> still BLOCK.

NOTE: several kanban test modules purge ``sys.modules['hermes_cli.*']`` mid-session, so
module-level imports would bind a stale module object and the patch would miss the gate.
Every test resolves its modules fresh via ``importlib``.
"""
from __future__ import annotations

import importlib
import json

HEAD = "58c16fd8" + "a" * 32
MERGE = "8fd3f25f" + "b" * 32


def _mods():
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
    """Patch the acceptance seam. ``state`` keys:
        merged, review_decision, protection_denied, rules_error,
        check_runs (list of (name, conclusion, head_sha)), protection_required
    """
    kb, kbc, acc, store = _mods()

    def graphql(query, profile_home, *, tolerate_field_denial=False):
        pr = {"headRefOid": HEAD, "baseRefName": "main",
              "state": "MERGED" if state.get("merged") else "OPEN",
              "merged": state.get("merged", False),
              "mergeCommit": {"oid": MERGE} if state.get("merged") else None,
              "reviewDecision": state.get("review_decision"),
              "baseRef": {"branchProtectionRule": state.get("protection_rule")}}
        payload = {"data": {"repository": {"pullRequest": pr}}}
        if state.get("protection_denied") and tolerate_field_denial:
            payload["errors"] = [{"type": "FORBIDDEN",
                                  "message": "Resource not accessible by personal access token",
                                  "path": ["repository", "pullRequest", "baseRef",
                                           "branchProtectionRule"]}]
        return payload

    def api(endpoint, *, query=None, paginate=False, profile_home=None):
        if endpoint == "graphql":
            return graphql(query, profile_home, tolerate_field_denial=False)
        if "/rules/branches/" in endpoint:
            if state.get("rules_error"):
                raise acc._GateAuthError(state["rules_error"])
            return state.get("rules", [[]])
        if "/check-runs" in endpoint:
            runs = [{"id": i + 1, "name": name, "head_sha": head_sha,
                     "app": {"id": 1}, "status": "completed", "conclusion": conclusion,
                     "html_url": f"https://github.com/acme/repo/actions/runs/{i + 1}"}
                    for i, (name, conclusion, head_sha) in enumerate(state.get("check_runs", []))]
            return [{"total_count": len(runs), "check_runs": runs}]
        if "/statuses" in endpoint:
            return [[]]
        if "/pulls/" in endpoint and "/reviews" in endpoint:
            return [state.get("reviews", [])]
        if "/commits/" in endpoint and "/check-runs" not in endpoint and "/statuses" not in endpoint:
            return {"sha": endpoint.rsplit("/", 1)[-1]}
        if "/pulls/" in endpoint:
            return {"head": {"sha": HEAD}, "base": {"ref": "main"},
                    "state": "closed" if state.get("merged") else "open",
                    "merged": state.get("merged", False)}
        raise AssertionError(f"unexpected endpoint {endpoint}")

    monkeypatch.setattr(acc, "_api", api)
    monkeypatch.setattr(acc, "_graphql", graphql)
    monkeypatch.setattr(store, "collect_acceptance", acc.collect_acceptance)
    return kb, kbc, acc, store


def test_unreadable_protection_with_approved_green_head_completes_and_records_the_note(monkeypatch):
    """The card t_8234393d shape: policy refused, head APPROVED and green -> complete.

    The unreadable state and its reason must land on the receipt so the pass is not silent.
    """
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": False,
        "review_decision": "APPROVED",
        "protection_denied": True,           # GraphQL branchProtectionRule FORBIDDEN
        "rules_error": "HTTP 403 on repos/acme/repo/rules/branches/main",
        "check_runs": [("php", "success", HEAD), ("node", "success", HEAD)],
    })
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="approved-green", completion_contract="acme/repo")
        assert kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"}), \
            kb.get_task(conn, tid).last_failure_error
        assert kb.get_task(conn, tid).status == "done"
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is True
        assert receipt["classification"] == "success"
        # The note is the whole point: unreadable must be recorded, not swallowed.
        assert receipt["protection"]["state"] == "unreadable"
        assert "FORBIDDEN" in receipt["protection"]["reason"]
        assert "could not be read" in receipt["detail"]
        assert "Protection state could not be read" in receipt["detail"]
        assert receipt["head_sha"] == HEAD
        assert [c["conclusion"] for c in receipt["checks"]] == ["success", "success"]


def test_unreadable_protection_with_unapproved_head_still_blocks(monkeypatch):
    """No approval at the head: the unreadable policy is no excuse to wave it through."""
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": False,
        "review_decision": "REVIEW_REQUIRED",
        "protection_denied": True,
        "rules_error": "HTTP 403 on repos/acme/repo/rules/branches/main",
        "check_runs": [("php", "success", HEAD)],
    })
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="unapproved", completion_contract="acme/repo")
        assert not kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status != "done"
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is False
        assert receipt["classification"] == "infra"     # a checker read failure, not a work verdict
        assert receipt["cause"] == "checker"
        assert receipt["protection"]["state"] == "unreadable"
        assert "no approving review is recorded" in receipt["detail"]


def test_unreadable_protection_with_approved_head_but_red_check_still_blocks(monkeypatch):
    """APPROVED is not enough when a check-run at the head is not green."""
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": False,
        "review_decision": "APPROVED",
        "protection_denied": True,
        "rules_error": "HTTP 403 on repos/acme/repo/rules/branches/main",
        "check_runs": [("php", "success", HEAD), ("node", "failure", HEAD)],
    })
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="approved-red", completion_contract="acme/repo")
        assert not kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is False
        assert receipt["classification"] == "failure"
        assert receipt["cause"] == "work"
        assert receipt["protection"]["state"] == "unreadable"


def test_readable_unsatisfied_state_still_blocks(monkeypatch):
    """A READABLE policy that demands a check the head does not satisfy still refuses."""
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": False,
        "review_decision": "APPROVED",
        "protection_denied": False,
        "protection_rule": {"requiredStatusChecks": [{"context": "php", "app": {"databaseId": 1}}]},
        "check_runs": [("php", "failure", HEAD)],
    })
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="readable-red", completion_contract="acme/repo")
        assert not kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is False
        assert receipt["classification"] == "failure"
        assert receipt["cause"] == "work"
        assert receipt["protection"] == {"state": "readable"}
        assert receipt["required"] == [{"context": "php", "app_id": 1}]


def test_readable_satisfied_state_still_completes(monkeypatch):
    """The readable-and-satisfied path must keep working exactly as before."""
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": False,
        "review_decision": "APPROVED",
        "protection_denied": False,
        "protection_rule": {"requiredStatusChecks": [{"context": "php", "app": {"databaseId": 1}}]},
        "check_runs": [("php", "success", HEAD)],
    })
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="readable-green", completion_contract="acme/repo")
        assert kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is True
        assert receipt["classification"] == "success"
        assert receipt["protection"] == {"state": "readable"}


def test_merged_pr_with_unreadable_policy_records_the_note(monkeypatch):
    """The merged short-circuit already completes; it must now SAY the policy was unreadable."""
    kb, kbc, _acc, _store = _install(monkeypatch, {
        "merged": True,
        "review_decision": "APPROVED",
        "protection_denied": True,
        "protection_rule": None,
        "reviews": [{"id": 6299654063, "user": {"login": "sinbros-reviewer[bot]"},
                     "state": "APPROVED", "commit_id": HEAD,
                     "submitted_at": "2026-12-11T13:42:51Z"}],
    })
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="merged-unreadable", completion_contract="acme/repo")
        assert kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["classification"] == "merged"
        assert receipt["ok"] is True
        assert receipt["protection"]["state"] == "unreadable"
        assert "Protection state could not be read" in receipt["detail"]
        assert receipt["approvals"][0]["at_head"] is True


def test_ci_check_runs_403_falls_back_to_minted_ci_app_token(monkeypatch):
    """When the assignee's static PAT 403s on check-runs, _api_ci mints a purpose=ci App
    token, verifies CI, stamps checks_login on the receipt, and completes the card."""
    kb, kbc, acc, _store = _install(monkeypatch, {
        "merged": False,
        "review_decision": "APPROVED",
        "protection_denied": True,
        "rules_error": None,
        "check_runs": [("php artisan test", "success", HEAD), ("branch-has-ticket", "success", HEAD)],
    })
    orig_api = acc._api

    def api_with_403_on_checks(endpoint, *, query=None, paginate=False, profile_home=None):
        if "/check-runs" in endpoint or "/statuses" in endpoint:
            raise acc._GateAuthError(f"HTTP 403 on {endpoint.split('?')[0]}")
        return orig_api(endpoint, query=query, paginate=paginate, profile_home=profile_home)

    seen_tokens = []

    def fake_api_with_token(endpoint, token, *, paginate=False, profile_home=None):
        seen_tokens.append((endpoint, token))
        return orig_api(endpoint, paginate=paginate, profile_home=profile_home)

    monkeypatch.setattr(acc, "_api", api_with_403_on_checks)
    monkeypatch.setattr(acc, "_mint_ci_token", lambda repo: ("ghs_fake_ci_tok", "github-app-reviewer:ci"))
    monkeypatch.setattr(acc, "_api_with_token", fake_api_with_token)

    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="pat-403-ci-fallback", completion_contract="acme/repo")
        assert kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is True
        assert receipt["classification"] == "success"
        assert receipt["checks_login"] == "github-app-reviewer:ci"
        assert len(seen_tokens) == 1
        assert "/check-runs" in seen_tokens[0][0]


def test_ci_check_runs_403_without_app_mint_still_blocks_as_infra(monkeypatch):
    """If no CI App mint is available when the static PAT 403s, keep failing closed as infra."""
    kb, kbc, acc, _store = _install(monkeypatch, {
        "merged": False,
        "review_decision": "APPROVED",
        "protection_denied": True,
        "rules_error": None,
        "check_runs": [("php", "success", HEAD)],
    })
    orig_api = acc._api

    def api_with_403_on_checks(endpoint, *, query=None, paginate=False, profile_home=None):
        if "/check-runs" in endpoint:
            raise acc._GateAuthError(f"HTTP 403 on {endpoint.split('?')[0]}")
        return orig_api(endpoint, query=query, paginate=paginate, profile_home=profile_home)

    monkeypatch.setattr(acc, "_api", api_with_403_on_checks)
    monkeypatch.setattr(acc, "_mint_ci_token", lambda repo: None)

    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="pat-403-no-mint", completion_contract="acme/repo")
        assert not kb.complete_task(
            conn, tid, result="published",
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["ok"] is False
        assert receipt["classification"] == "infra"
        assert "checks_login" not in receipt
