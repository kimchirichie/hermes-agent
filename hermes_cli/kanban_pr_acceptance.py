"""Exact-head GitHub acceptance for explicitly declared PR tasks.

Network work happens outside SQLite transactions. The lifecycle owner persists
receipts only after rechecking the captured run/status/contract under its lock.

``gh`` runs as the card's assignee profile (``profile_home``), not the ambient
login: :func:`_gh_env` resolves that profile's own credentials/config for the
subprocess — a multi-profile host's default ``gh`` login cannot read another
org's private repos (#122689).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PR = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")
_CI_TOKEN_CACHE: dict[str, tuple[str, float, str]] = {}
_CREDBROKER_CANDIDATES = (
    "/Volumes/Projects/ricks-policies/ricks-shared-skills/devops/credential-brokering/scripts",
    os.path.expanduser("~/.hermes-shared-skills/devops/credential-brokering/scripts"),
    os.path.expanduser("~/.gemini/config/skills/credential-brokering/scripts"),
)


def validate_contract(value: str | None) -> str:
    if value is None or value == "local-only":
        return "local-only"
    if not isinstance(value, str) or not (_REPO.fullmatch(value) or _PR.fullmatch(value)):
        raise ValueError("completion_contract must be local-only, OWNER/REPO, or an exact GitHub PR URL")
    return value


def _api(endpoint: str, *, query: str | None = None, paginate: bool = False,
         profile_home: str | None = None):
    command = ["gh", "api", endpoint, "--hostname", "github.com"]
    if query is not None:
        command += ["-f", "query=" + query]
    if paginate:
        command += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=30,
                                check=True, env=_gh_env(profile_home))
    except subprocess.CalledProcessError as exc:
        # 401/403/404 = the login cannot see this repository (wrong profile identity
        # or missing grant), not a transient API failure. Persist only the status
        # code + endpoint, never gh's stderr (credentials/host details).
        denied = re.search(r"HTTP (40[134])", exc.stderr or "")
        if denied:
            raise _GateAuthError(f"HTTP {denied[1]} on {endpoint.split('?')[0]}") from None
        if exc.returncode == 4:  # gh's authentication-required exit: this profile has no login
            raise _GateAuthError(f"gh has no login for {endpoint.split('?')[0]}") from None
        raise
    value = json.loads(result.stdout)
    if isinstance(value, dict) and value.get("errors"):
        raise ValueError("GitHub returned incomplete GraphQL evidence")
    return value


def _credbroker_scripts_dir() -> Path | None:
    override = os.environ.get("HERMES_CREDBROKER_SCRIPTS", "").strip()
    candidates = ([override] if override else []) + list(_CREDBROKER_CANDIDATES)
    for raw in candidates:
        p = Path(raw)
        if (p / "credbroker.py").is_file() and (p / "github_app.py").is_file():
            return p
    return None


def _mint_ci_token(repo: str) -> tuple[str, str] | None:
    """Mint a short-lived, single-repo ``purpose=ci`` GitHub App token via credbroker.

    Worker and reviewer fine-grained PATs intentionally omit Checks/Commit statuses read
    (see skill ``github-identities``). When a CI read (``check-runs`` or ``statuses``)
    answers HTTP 403 on the assignee's static PAT, minting ``purpose=ci`` from
    ``sinbros-reviewer`` (read-only on contents, read on actions/checks/statuses) —
    falling back to ``sinbros-author`` — lets the acceptance gate verify CI without
    widening any static PAT or falling back to the host user's ambient ``gh`` login.
    Returns ``(token, login_label)`` or ``None`` if unavailable/unsupported for ``repo``.
    Never prints, logs, or writes the token to disk.
    """
    now = time.time()
    cached = _CI_TOKEN_CACHE.get(repo)
    if cached and cached[1] - 300.0 > now:
        return cached[0], cached[2]

    scripts_dir = _credbroker_scripts_dir()
    if scripts_dir is None:
        return None
    credbroker = str(scripts_dir / "credbroker.py")
    py = sys.executable or "python3"
    # Run under credbroker so the App private key path + App ID stay out of this process's env.
    # Emit JSON to stdout only (captured in memory, never logged).
    mint_code = (
        "import json, sys; "
        f"sys.path.insert(0, {str(scripts_dir)!r}); "
        "import github_app; "
        "tok, exp, _perms = github_app.mint(sys.argv[1], sys.argv[2], 'ci'); "
        "assert isinstance(tok, str) and tok, 'empty token'; "
        "print(json.dumps({'token': tok, 'expires_at': exp}))"
    )
    for role, service in (("reviewer", "github-app-reviewer"), ("author", "github-app-author")):
        try:
            proc = subprocess.run(
                [py, credbroker, "env", service, "--", py, "-c", mint_code, role, repo],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=True,
            )
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            tok = data.get("token")
            if not isinstance(tok, str) or not tok:
                continue
            exp_raw = data.get("expires_at")
            exp_ts = now + 3000.0
            if isinstance(exp_raw, str) and exp_raw:
                try:
                    exp_ts = datetime.fromisoformat(exp_raw).timestamp()
                except ValueError:
                    pass
            label = f"github-app-{role}:ci"
            _CI_TOKEN_CACHE[repo] = (tok, exp_ts, label)
            return tok, label
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
            continue
    return None


def _api_with_token(endpoint: str, token: str, *, paginate: bool = False,
                    profile_home: str | None = None):
    """Run ``gh api`` using an explicit in-memory bearer token (never ambient login)."""
    command = ["gh", "api", endpoint, "--hostname", "github.com"]
    if paginate:
        command += ["--paginate", "--slurp"]
    env = dict(_gh_env(profile_home) or os.environ)
    for key in _GH_LOGIN_KEYS:
        env.pop(key, None)
    env["GH_TOKEN"] = token
    env["GITHUB_TOKEN"] = token
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=30,
                                check=True, env=env)
    except subprocess.CalledProcessError as exc:
        denied = re.search(r"HTTP (40[134])", exc.stderr or "")
        if denied:
            raise _GateAuthError(f"HTTP {denied[1]} on {endpoint.split('?')[0]}") from None
        if exc.returncode == 4:
            raise _GateAuthError(f"gh has no login for {endpoint.split('?')[0]}") from None
        raise
    value = json.loads(result.stdout)
    if isinstance(value, dict) and value.get("errors"):
        raise ValueError("GitHub returned incomplete GraphQL evidence")
    return value


def _api_ci(endpoint: str, repo: str, *, paginate: bool = False,
            profile_home: str | None = None, receipt: dict | None = None):
    """Read a CI endpoint (``check-runs`` / ``statuses``), falling back to a repo-scoped
    ``purpose=ci`` GitHub App token if the assignee's static PAT gets HTTP 403."""
    try:
        return _api(endpoint, paginate=paginate, profile_home=profile_home)
    except _GateAuthError as exc:
        if "HTTP 403" not in str(exc):
            raise
        minted = _mint_ci_token(repo)
        if not minted:
            raise
        token, label = minted
        try:
            data = _api_with_token(endpoint, token, paginate=paginate, profile_home=profile_home)
        except _GateAuthError:
            _CI_TOKEN_CACHE.pop(repo, None)
            raise
        if receipt is not None:
            receipt["checks_login"] = label
        return data


def _graphql(query: str, profile_home: str | None, *, tolerate_field_denial: bool = False):
    """``_api('graphql', ...)`` that keeps the payload when a FIELD is unreadable.

    ``gh`` exits non-zero on ANY GraphQL error even when the response carries the data
    we asked for. A fine-grained PAT is FORBIDDEN on some subfields — classic
    ``branchProtectionRule`` among them — and discarding that payload is what produced
    ``head_sha: null`` + ``classification: infra`` on merged PRs (t_0a204f22). When the
    caller only needs always-readable fields, keep the partial data and let it decide.
    """
    try:
        return _api("graphql", query=query, profile_home=profile_home)
    except subprocess.CalledProcessError as exc:
        if tolerate_field_denial:
            partial = _partial_data(exc.stdout)
            if partial is not None:
                return partial
        raise
    except ValueError:
        raise


# GraphQL error types that mean "this login may not read that FIELD", not "the read
# failed": the rest of the payload is still authoritative. UNAUTHORIZED is NOT here —
# that is a missing login and must surface as auth.
_FIELD_DENIAL_TYPES = frozenset({"FORBIDDEN", "INSUFFICIENT_SCOPES"})


def _partial_data(stdout: str | None):
    """GraphQL payload whose only errors are field-level denials, else None."""
    if not stdout:
        return None
    try:
        payload = json.loads(stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or not payload.get("data"):
        return None
    errors = payload.get("errors") or []
    if not errors or not all(isinstance(e, dict) and e.get("type") in _FIELD_DENIAL_TYPES
                             for e in errors):
        return None
    return payload



class _GateAuthError(RuntimeError):
    """gh was refused at HTTP 401/403/404 (or GraphQL returned no repository):
    this profile's login cannot see the repo — an identity problem to fix, not
    an infrastructure blip to retry."""


# Every key gh can read a login from, github.com and GitHub Enterprise alike. All of them are
# dropped from the launcher's env for a routed child; only _GH_GITHUB_LOGIN_KEYS come back.
_GH_LOGIN_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
)
# Every call here targets github.com (`--hostname github.com`, github.com PR URLs), where gh
# ignores the enterprise token vars and GH_HOST. So only these are re-added from the profile, and
# only these prove a login: an enterprise-only profile must still get the fail-closed pin below,
# or gh falls through to the launcher's ~/.config/gh/hosts.yml for github.com.
_GH_GITHUB_LOGIN_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR")
# Not a login, but gh cannot reach github.com without them where the profile's .env sets them
# (a proxy in .env is documented; a routed child loses the launcher's .env copy).
_GH_TRANSPORT_KEYS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy",
                      "http_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR")


def _gh_env(profile_home: str | None) -> dict[str, str] | None:
    """Child env for ``gh``: the card's profile identity when one is resolvable.

    The completion boundary runs in the worker (assignee), the CLI, or a
    reviewer/dispatcher turn, so an ambient ``gh`` login is whichever process
    happened to call it (#122689). gh needs only its own login, so the env keeps
    the provider scrub — ``served_profile_child_env(inherit_credentials=False)``,
    its "caller re-adds the few keys the child needs" contract — and re-adds
    exactly gh's github.com login keys (``_GH_GITHUB_LOGIN_KEYS``) from the target profile's own secret scope
    instead of overlaying the whole scope (#134669: the gh child never needs
    the assignee's provider keys or adapter secrets).
    ``None`` keeps the ambient env — unassigned cards behave exactly as before.

    A profile with no login of its own reads as the HOST login instead of failing
    closed on a config dir that does not exist (t_f8543017). Failing closed made
    every PR-contract card assigned to a profile that has never been given a
    GitHub identity permanently unclosable — mumu, sarah and rick hold no
    ``GH_TOKEN`` and no ``<profile>/gh/hosts.yml``, and the gateway serves cards
    from the launch home, so ``gh`` exited 4 ("no login") on fused, deployed work
    (omni-pipeline#1232 closed as ``auth``; already-merged PR, nothing missing).
    The read stays read-only board verification, and :func:`_gh_login` stamps
    which login produced it on the receipt, so it is never silent.
    """
    if not profile_home:
        return None
    from agent.secret_scope import build_profile_secret_scope
    from terminal_backends.local import _is_routed_home, hermes_subprocess_env, served_profile_child_env
    base = hermes_subprocess_env(inherit_credentials=False)
    routed = _is_routed_home(profile_home)
    host_config = os.environ.get("GH_CONFIG_DIR") or ""
    if routed:
        # The launcher's own gh login must not reach the child: GH_TOKEN/GITHUB_TOKEN are
        # already scrubbed by hermes_subprocess_env, but the enterprise trio (GH_HOST,
        # GH_/GITHUB_ENTERPRISE_TOKEN) is on no strip list, and a surviving ambient token
        # would reach the child (#122689, the GHE case). The target's own github.com login keys
        # are re-added from its secret scope below.
        for key in _GH_LOGIN_KEYS:
            base.pop(key, None)
    env = served_profile_child_env(base=base, target_home=profile_home, inherit_credentials=False)
    scope = build_profile_secret_scope(Path(profile_home))
    env.update((key, scope[key]) for key in _GH_GITHUB_LOGIN_KEYS if scope.get(key))
    env.update((key, scope[key]) for key in _GH_TRANSPORT_KEYS if key in scope)  # NO_PROXY= clears
    if routed and not (env.keys() & set(_GH_GITHUB_LOGIN_KEYS)):
        # HOME/XDG_CONFIG_HOME are still the launch process's, so an unset GH_CONFIG_DIR
        # means gh reads the HOST user's login. Prefer a profile-owned config when one
        # exists (it is that profile's identity), then the host's, then gh's own default.
        own = Path(profile_home) / "gh"
        if (own / "hosts.yml").is_file():
            env["GH_CONFIG_DIR"] = str(own)
        elif host_config:
            env["GH_CONFIG_DIR"] = host_config
        # else: leave it unset — gh falls through to the host user's ~/.config/gh.
    return env


def _gh_login(profile_home: str | None) -> str:
    """Which login reads the repository: the card's profile, or the host's own.

    Recorded on every receipt so a read made by the host login is visible instead of
    silent (#122689): ``profile`` means the assignee's own credentials answered.
    """
    if not profile_home:
        return "host"
    from agent.secret_scope import build_profile_secret_scope
    scope = build_profile_secret_scope(Path(profile_home))
    if any(scope.get(key) for key in _GH_GITHUB_LOGIN_KEYS):
        return "profile"
    return "profile" if (Path(profile_home) / "gh" / "hosts.yml").is_file() else "host"



def _assignee_profile_home(assignee: str | None) -> str | None:
    """Home whose ``gh`` login must read the contract repo — the assignee's, resolved
    exactly as the dispatcher resolves the worker's home — or None (unassigned) so the
    ambient login is used. An assigned card whose profile cannot be resolved is an
    identity failure (``auth``), never a silent fall-through to the ambient login."""
    if not assignee:
        return None
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    try:
        return resolve_profile_env(normalize_profile_name(assignee))
    except (FileNotFoundError, ValueError):
        raise _GateAuthError(f"assignee profile {assignee!r} cannot be resolved") from None


def collect_acceptance(contract: str, published_pr: str | None,
                       assignee: str | None = None) -> dict:
    receipt = {"ok": False, "classification": "missing", "head_sha": None,
               "pr_url": published_pr, "checks": [],
               "recovery": "Fix required failures, rerun infrastructure checks or wait, then retry completion. "
                           "Use kanban_block if human input is needed; receipts remain on the task event log."}
    try:
        profile_home = _assignee_profile_home(assignee)
        receipt["login"] = _gh_login(profile_home)
        declared = _PR.fullmatch(contract)
        url = contract if declared else published_pr
        match = _PR.fullmatch(url or "")
        if not match or (not declared and match[1] != contract) or (declared and published_pr and published_pr != contract):
            receipt["detail"] = "Supply metadata.published_pr matching the persisted completion contract."
            return _settle(receipt)
        repo, number = match[1], int(match[2])
        receipt["pr_url"] = url
        owner, name = repo.split("/")
        query = (f'{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)})'
                 f'{{pullRequest(number:{number:d})'
                 '{headRefOid baseRefName state merged mergeCommit{oid} reviewDecision\n'
                 '            baseRef{branchProtectionRule{requiredStatusChecks'
                 '{context app{databaseId}}}}}}}')
        # A fine-grained PAT is FORBIDDEN on classic branchProtectionRule, and gh fails the
        # whole call on that one field error. Keep the payload: head/state/merge are the
        # fields this gate actually needs (t_0a204f22).
        payload = _graphql(query, profile_home, tolerate_field_denial=True)
        repository = payload["data"]["repository"]
        if repository is None:
            # A private repo the login cannot read resolves to null, not an error.
            raise _GateAuthError(f"HTTP 404 on graphql {repo}")
        denied = bool(payload.get("errors"))
        pr = repository["pullRequest"]
        sha, branch = pr["headRefOid"], pr["baseRefName"]
        receipt["head_sha"] = sha
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or pr["state"] not in {"OPEN", "MERGED"}:
            raise ValueError("PR is closed or current head is unavailable")
        protection = (pr.get("baseRef") or {}).get("branchProtectionRule") or {}
        required = {(r["context"], (r.get("app") or {}).get("databaseId")) for r in protection.get("requiredStatusChecks", [])}
        if pr["state"] == "MERGED" and pr.get("merged"):
            # A merged PR is finished work, and there is no head left to demand check-runs
            # for. GitHub enforced whatever the repository requires at merge time; the merge
            # commit is the terminal evidence (t_0a204f22). Required contexts, when the
            # policy was readable, are recorded for the audit trail but do not veto.
            #
            # This short-circuit runs BEFORE the rules read on purpose (t_f8543017). Both
            # policy reads need rights a lane token cannot hold: the GraphQL
            # branchProtectionRule field is FORBIDDEN to every fine-grained PAT and App
            # token, and `GET /branches/{b}/protection` needs repository administration. A
            # merged PR must never be held open by a read about a policy the merge already
            # satisfied, or shipped work becomes unclosable in every lane without admin.
            receipt["required"] = [{"context": c, "app_id": a} for c, a in sorted(required, key=str)]
            # Three states, not two (t_cedd6cfe): a refused policy read must be RECORDED,
            # never silently dropped. The merge is still terminal evidence, so this does
            # not veto - but the receipt says the policy was unreadable.
            receipt["protection"] = (
                {"state": "unreadable",
                 "reason": "GraphQL branchProtectionRule FORBIDDEN for this login"}
                if denied else {"state": "readable"})
            return _settle(_merged_acceptance(receipt, repo, number, pr, sha, profile_home))
        # Read the branch's required-check policy: THREE outcomes, not two (t_cedd6cfe).
        # See :func:`_read_required_policy` for why "denied" alone is not unreadability.
        required, rules_error = _read_required_policy(repo, branch, required, profile_home)
        receipt["required"] = [{"context": c, "app_id": a} for c, a in sorted(required, key=str)]
        if denied and not required:
            # Neither read established a policy: the GraphQL field was refused and the rules
            # read gave nothing (or was refused outright). This is UNREADABLE, not "no checks".
            return _settle(_unreadable_policy_acceptance(
                receipt, repo, number, sha, pr, profile_home,
                _unreadable_reason(rules_error)))
        receipt["protection"] = {"state": "readable"}
        if not required:
            receipt["detail"] = "No repository-required checks are configured; explicitly use a local-only contract for non-CI tasks."
            return _settle(receipt)
        pages = _api_ci(f"repos/{repo}/commits/{sha}/check-runs?per_page=100&filter=latest",
                        repo, paginate=True, profile_home=profile_home, receipt=receipt)
        runs = [run for page in pages for run in page["check_runs"]]
        if len({r["id"] for r in runs}) != pages[0]["total_count"]:
            raise ValueError("Incomplete check-run pagination")
        statuses = [{**s, "sha": sha} for page in _api_ci(f"repos/{repo}/commits/{sha}/statuses?per_page=100",
                                                          repo, paginate=True, profile_home=profile_home,
                                                          receipt=receipt) for s in page]
        outcomes = []
        workflows: dict | None = None  # read only when a required check has several runs
        for context, app_id in sorted(required, key=str):
            matching = [r for r in runs if r["name"] == context and
                        (app_id in (None, -1) or r["app"]["id"] == app_id)]
            # Status APIs expose an actor, not the originating integration ID.
            observed = [s for s in statuses if s["context"] == context]
            latest = max(observed, key=lambda s: s["id"]) if observed else None
            if len(matching) > 1 and workflows is None:
                workflows = _suite_workflows(repo, sha, profile_home)
            selected = _newest_per_workflow(matching, workflows or {}) + ([latest] if latest and app_id in (None, -1) else [])
            if not selected:
                if latest and app_id is not None and app_id != -1:
                    outcomes.append(_record_unverifiable_status(receipt, latest, sha, app_id))
                else:
                    outcomes.append("missing")
                    receipt["checks"].append({"name": context, "classification": "missing", "head_sha": sha})
            for check in selected:
                is_run = "conclusion" in check
                outcome = check.get("conclusion") if is_run else check["state"]
                classification = _classify(check, sha, outcome, is_run)
                if classification == "failure" and is_run and _suite_cancelled(check, repo, profile_home):
                    classification = "pending"
                outcomes.append(classification)
                receipt["checks"].append({"name": context, "id": check["id"],
                    "url": check.get("html_url") or check.get("target_url"),
                    "head_sha": check.get("head_sha", check.get("sha")),
                    "classification": classification, "conclusion": outcome})
        # Re-read after all pages: old-head successes are never transferable.
        current = _api(f"repos/{repo}/pulls/{number}", profile_home=profile_home)
        if current["head"]["sha"] != sha or current["base"]["ref"] != branch or (current["state"] == "closed" and not current.get("merged")):
            receipt.update(classification="stale", detail="PR head/base changed while collecting evidence; retry.")
            return _settle(receipt)
        first = next((x for x in outcomes if x != "success"), "missing" if not outcomes else "success")
        # Waiting never clears a real failure, so one is named ahead of a check still pending.
        receipt["classification"] = "failure" if first == "pending" and "failure" in outcomes else first
        receipt["ok"] = receipt["classification"] == "success"
        return _settle(receipt)
    except _GateAuthError as exc:
        if not assignee:
            login = "the ambient gh login"
        elif receipt.get("login") == "profile":
            login = f"assignee profile {assignee!r}'s gh login"
        else:
            login = (f"the host gh login (profile {assignee!r} has no login of its own, and "
                     f"neither login can read the repository)")
        receipt.update(classification="auth",
                       detail=f"GitHub refused the acceptance read ({exc}) as {login}; "
                              "fix that profile's GitHub credentials/access to the repository, then retry completion.")
        return _settle(receipt)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError):
        # Never persist gh stderr (credentials/host details); the failed phase is actionable.
        receipt.update(classification="infra",
                       detail="The acceptance checker could not read GitHub: the API read failed or "
                              "returned incomplete evidence. This is a checker-side failure, not a "
                              "judgement on the card's work.",
                       recovery="Retry completion when GitHub is readable again. No work change is implied; "
                                "use kanban_block only if the card cannot wait.")
        return _settle(receipt)


# A classification that says "the checker could not read GitHub", not "the work is
# unverified". Downstream sweeps read ``receipt["cause"]`` to tell the two apart.
_CHECKER_CLASSIFICATIONS = frozenset({"auth", "infra", "stale"})


def _settle(receipt: dict) -> dict:
    """Stamp ``cause`` so a failed read is never read as a work defect (t_0a204f22)."""
    if not receipt.get("ok"):
        receipt["cause"] = ("checker" if receipt.get("classification") in _CHECKER_CLASSIFICATIONS
                            else "work")
    return receipt


def _merged_acceptance(receipt: dict, repo: str, number: int, pr: dict, sha: str,
                       profile_home: str | None) -> dict:
    """A merged PR is terminal evidence: verify the merge commit and the reviews at the
    merged head instead of demanding check-runs for a head that no longer exists."""
    merge_oid = ((pr.get("mergeCommit") or {}).get("oid") or "")
    receipt["merge_commit"] = merge_oid or None
    receipt["review_decision"] = pr.get("reviewDecision")
    receipt["checks"] = []
    if not re.fullmatch(r"[0-9a-f]{40}", merge_oid):
        receipt.update(
            classification="missing",
            detail="PR is MERGED but GitHub returned no merge commit for it, so neither the "
                   "merge nor the required checks can be verified.",
            recovery="Record the merge commit on the card, or complete it through the board's "
                     "own review path; do not force completion.")
        return receipt
    verified = False
    try:
        commit = _api(f"repos/{repo}/commits/{merge_oid}", profile_home=profile_home)
        verified = isinstance(commit, dict) and commit.get("sha") == merge_oid
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError):
        verified = False
    approvals = _merged_head_approvals(repo, number, sha, profile_home)
    receipt["merge_commit_verified"] = verified
    receipt["approvals"] = approvals
    receipt["classification"] = "merged"
    receipt["ok"] = True
    protection_note = ""
    if (receipt.get("protection") or {}).get("state") == "unreadable":
        # Never silent (t_cedd6cfe): the merge stands, and the receipt says the policy read
        # was refused so nobody later mistakes this for a verified-policy completion.
        protection_note = (f" Protection state could not be read: "
                           f"{(receipt.get('protection') or {}).get('reason')}.")
    receipt["detail"] = (
        f"PR is merged as {merge_oid} (head {sha}); the merge is terminal evidence of the "
        f"published work. Merge commit readable: {'yes' if verified else 'no'}; "
        f"approving reviews recorded: {len(approvals)}; reviewDecision: {receipt['review_decision']}."
        + protection_note
    )
    receipt["recovery"] = "No action: the PR is merged and the card can complete."
    return receipt


def _read_required_policy(repo: str, branch: str, required: set,
                          profile_home: str | None) -> tuple[set, str | None]:
    """Union the REST ``/rules/branches`` required checks into *required*.

    Returns ``(required, error)`` where *error* is the refusal text when the rules read
    itself failed, else None. This is one of the three policy states (t_cedd6cfe): the
    caller combines it with the GraphQL ``branchProtectionRule`` outcome.

    ``denied`` on the GraphQL side is NOT unreadability by itself: that field is FORBIDDEN
    to every fine-grained PAT / App token, so it is refused for most lanes while
    ``/rules/branches`` answers the same policy fine. Only when this read also yields no
    policy do we genuinely lack one.
    """
    try:
        rules = _api(f"repos/{repo}/rules/branches/{quote(branch, safe='')}?per_page=100",
                     paginate=True, profile_home=profile_home)
    except _GateAuthError as exc:
        return required, str(exc)
    for page in rules:
        for rule in page:
            if rule["type"] == "required_status_checks":
                required.update((r["context"], r.get("integration_id"))
                                for r in rule["parameters"]["required_status_checks"])
    return required, None


def _unreadable_reason(rules_error: str | None) -> str:
    """The human-readable reason a policy could not be established (recorded on the receipt)."""
    reason = "GraphQL branchProtectionRule FORBIDDEN"
    if rules_error:
        return reason + f"; rules read refused ({rules_error})"
    return reason + "; /rules/branches returned no required status checks"


def _unreadable_policy_acceptance(receipt: dict, repo: str, number: int, sha: str, pr: dict,
                                  profile_home: str | None, reason: str) -> dict:
    """The required-check POLICY could not be read. Decide on evidence that does not need it.

    Three states, not two (t_cedd6cfe). This is the third one. The freeze it fixes: on
    OminousApp#936 the GraphQL ``branchProtectionRule`` field was FORBIDDEN to the lane's
    App token and ``/rules/branches`` answered nothing, so the policy read as "no required
    checks" and the card was refused for two days while its APPROVED, green PR had already
    merged and deployed. A credential fault must never become a work stoppage.

    The rule, and why it is not a hole:
      * An unapproved head still refuses. Nothing here waves through a PR that no reviewer
        accepted, and nothing here grants a merge - this gate runs at completion time, on a
        PR that already exists.
      * An APPROVED head still requires every check-run on that exact head to be green.
        Without a policy we cannot name the REQUIRED contexts, so we demand the strongest
        evidence we can read: every check-run at ``sha`` succeeded and none is pending.
      * Whatever we decided, ``protection`` records ``unreadable`` and the reason, so the
        receipt is never silent about the missing read.
    """
    receipt["protection"] = {"state": "unreadable", "reason": reason}
    decision = pr.get("reviewDecision")
    receipt["review_decision"] = decision
    if decision != "APPROVED":
        # Still refuses - the card's requirement is only that an unapproved head keeps
        # blocking. The classification stays a CHECKER fact (``infra`` / cause ``checker``):
        # the read failed, so no verdict on the work is possible, and the retry budget is
        # not spent on a credential fault. The missing approval is named in the detail so
        # the next reader sees both facts, and the unreadable policy is recorded above.
        receipt.update(
            classification="infra",
            detail=(f"The branch-protection policy could not be read ({reason}), so the "
                    f"required-check set is unknown, and no approving review is recorded at "
                    f"head {sha} (reviewDecision: {decision or 'none'}). This is a checker-side "
                    f"read failure, not a verdict on the card's work; the head is not accepted "
                    f"because it has no approval."),
            recovery=("Get an approving review at this head, or retry completion once the "
                      "protection policy is readable. No work change is implied by the read "
                      "failure itself."))
        return receipt
    # APPROVED: demand green check-runs at the exact head, the strongest readable evidence.
    try:
        pages = _api_ci(f"repos/{repo}/commits/{sha}/check-runs?per_page=100&filter=latest",
                        repo, paginate=True, profile_home=profile_home, receipt=receipt)
        runs = [run for page in pages for run in page["check_runs"]]
        if len({r["id"] for r in runs}) != pages[0]["total_count"]:
            raise ValueError("Incomplete check-run pagination")
    except (_GateAuthError, OSError, subprocess.SubprocessError, ValueError, KeyError,
            TypeError, IndexError):
        receipt.update(
            classification="infra",
            detail=(f"The branch-protection policy could not be read ({reason}), and the "
                    f"check-runs at head {sha} could not be read either, so neither the "
                    f"policy nor the head's CI is verifiable. The card's work is not judged."),
            recovery="Retry completion when GitHub's check-run read is available again.")
        return receipt
    outcomes = []
    for run in runs:
        classification = _classify(run, sha, run.get("conclusion"), True)
        outcomes.append(classification)
        receipt["checks"].append({"name": run["name"], "id": run["id"],
            "url": run.get("html_url"), "head_sha": run.get("head_sha"),
            "classification": classification, "conclusion": run.get("conclusion")})
    # Old-head successes are never transferable, and a pending run is not a success.
    if not outcomes:
        receipt.update(
            classification="infra",
            detail=(f"The branch-protection policy could not be read ({reason}), and head "
                    f"{sha} carries no check-runs, so nothing about its CI can be verified."),
            recovery="Retry completion when the head has check-runs, or use a local-only "
                     "contract for a task with no CI.")
        return receipt
    # Re-read the PR: the head must still be the one the approvals and runs describe.
    try:
        current = _api(f"repos/{repo}/pulls/{number}", profile_home=profile_home)
        if current["head"]["sha"] != sha:
            receipt.update(classification="stale",
                           detail="PR head changed while collecting evidence; retry.")
            return receipt
    except (_GateAuthError, OSError, subprocess.SubprocessError, ValueError, KeyError,
            TypeError, IndexError):
        receipt.update(
            classification="infra",
            detail=(f"The branch-protection policy could not be read ({reason}), and the PR "
                    f"head could not be re-read to confirm the evidence still applies."),
            recovery="Retry completion when GitHub's PR read is available again.")
        return receipt
    worst = next((x for x in outcomes if x != "success"), None)
    if worst is not None:
        receipt.update(
            classification=worst,
            detail=(f"The branch-protection policy could not be read ({reason}), so the "
                    f"required-check set is unknown; judged instead on every check-run at "
                    f"head {sha}, where at least one is {worst}. The work is not accepted."),
            recovery="Fix the failing/pending checks at this head, then retry completion.")
        return receipt
    receipt.update(
        classification="success",
        ok=True,
        detail=(f"The branch-protection policy could not be read ({reason}), so the "
                f"required-check set is unknown. The card completes on the readable evidence "
                f"instead: head {sha} is APPROVED and all {len(outcomes)} check-run(s) at "
                f"that head are green. Protection state could not be read: {reason}."),
        recovery="No action: the head is APPROVED and green; the unreadable policy is "
                 "recorded on this receipt.")
    return receipt


def _merged_head_approvals(repo: str, number: int, sha: str,
                           profile_home: str | None) -> list[dict]:
    """Approving reviews on the PR, with the commit each approved. Best-effort: the merge
    itself already proves acceptance, so an unreadable review list is not a veto."""
    try:
        pages = _api(f"repos/{repo}/pulls/{number}/reviews?per_page=100",
                     paginate=True, profile_home=profile_home)
    except (_GateAuthError, OSError, subprocess.SubprocessError,
            ValueError, KeyError, TypeError, IndexError):
        return []
    approvals = []
    for page in pages:
        for review in page:
            if review.get("state") != "APPROVED":
                continue
            commit = review.get("commit_id") or ""
            approvals.append({
                "id": review.get("id"),
                "user": (review.get("user") or {}).get("login"),
                "commit": commit,
                "at_head": commit == sha,
                "submitted_at": review.get("submitted_at"),
            })
    return approvals


def _record_unverifiable_status(receipt: dict, status: dict, sha: str, app_id: int) -> str:
    """Retain observed status evidence without treating an actor as an App."""
    classification = "unverifiable_app"
    receipt["checks"].append({
        "name": status["context"], "id": status["id"], "url": status.get("target_url"),
        "head_sha": sha, "classification": classification,
        "conclusion": status["state"], "required_app_id": app_id,
    })
    receipt["detail"] = (
        "A required context exists as a commit status, but GitHub's status API does not "
        "expose its originating GitHub App ID; the configured app pin cannot be verified."
    )
    receipt["recovery"] = (
        "Obtain authoritative GitHub App attribution before retrying completion; "
        "do not remove the source pin or force completion. Use kanban_block to retain "
        "the task and workspace while this native capability is unavailable."
    )
    return classification


# A failed optional read (one that only refines evidence already in hand).
_READ_ERRORS = (_GateAuthError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError)


def _suite_workflows(repo: str, sha: str, profile_home: str | None) -> dict:
    """Check suite id -> the (workflow, trigger) that owns it, for this head's Actions runs.
    A suite absent here (another app's, or the listing failed) has no known workflow."""
    try:
        pages = _api(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100",
                     paginate=True, profile_home=profile_home)
        return {r["check_suite_id"]: (r["workflow_id"], r["event"]) for page in pages for r in page["workflow_runs"]}
    except _READ_ERRORS:
        return {}


def _newest_per_workflow(runs: list, workflows: dict) -> list:
    """Keep the newest same-name run of each workflow and trigger (#122688).

    ``filter=latest`` dedupes only within a check suite, so a re-triggered workflow
    leaves the superseded suite's cancelled run on the same head. Two workflows of one
    app can publish the same check name, and a manual run does not replace a pull request's,
    so the app alone never supersedes; a run whose workflow is unknown is always kept.
    Newest is the highest id (creation order, the order concurrency cancels by): a run
    cancelled while queued gets timestamps later than the replacement that cancelled it.
    """
    newest: dict = {}
    for run in sorted(runs, key=lambda r: r["id"]):
        newest[workflows.get((run.get("check_suite") or {}).get("id"), run["id"])] = run
    return list(newest.values())


def _suite_cancelled(run: dict, repo: str, profile_home: str | None) -> bool:
    """A gate job (``needs:`` + ``if: always()``) fails when the run it waits on is cancelled.
    Its suite then concludes ``cancelled``: the replacement run has not reported yet, so the
    card waits (``pending``) instead of telling the worker to fix a failure that never ran.
    Classification only; acceptance still needs a green newest run. A failed lookup keeps the
    failure already observed."""
    suite_id = (run.get("check_suite") or {}).get("id")
    if not suite_id:
        return False
    try:
        return _api(f"repos/{repo}/check-suites/{suite_id}", profile_home=profile_home).get("conclusion") == "cancelled"
    except _READ_ERRORS:
        return False


def _classify(check: dict, sha: str, outcome: str | None, is_run: bool) -> str:
    if check.get("head_sha", check.get("sha")) != sha:
        return "stale"
    if is_run and check.get("status") != "completed":
        return "pending"
    if outcome is None:
        return "infra"
    return {"success": "success", "failure": "failure", "error": "infra", "pending": "pending"}.get(outcome, "infra")
