"""Unit tests for board-scoped and per-card Kanban resource grants & default-deny isolation."""

from __future__ import annotations

import json
import pytest

from hermes_cli.kanban_board_defaults import (
    NO_REPOS_SENTINEL,
    format_allowed_repos_env,
    merge_docker_volumes,
    merge_skills,
    resolve_board_defaults,
)


CATALOG_CONFIG = {
    "kanban": {
        "repo_catalog": {
            "omni-pipeline": {
                "docker_volumes": ["/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro"],
                "git_url": "https://github.com/Sin-Brothers-LLC/omni-pipeline.git",
            },
            "OminousApp": {
                "docker_volumes": ["/var/lib/nexus/repos/OminousApp.git:/repo/OminousApp.git:ro"],
                "git_url": "https://github.com/Sin-Brothers-LLC/OminousApp.git",
            },
            "KiwiiDev": {
                "docker_volumes": ["/var/lib/nexus/repos/KiwiiDev.git:/repo/KiwiiDev.git:ro"],
                "git_url": "https://github.com/Sin-Brothers-LLC/KiwiiDev.git",
            },
            "oap-research-harness": {
                "git_url": "https://github.com/Sin-Brothers-LLC/oap-research-harness.git",
            },
        },
        "board_defaults": {
            "cs": {
                "profiles": ["worker", "reviewer"],
                "skills": ["omni-cs-sandbox-workflow"],
                "repos": ["omni-pipeline"],
                "allowed_repos": ["omni-pipeline"],
            },
            "oap": {
                "profiles": ["worker", "reviewer"],
                "skills": ["oap-sandbox-workflow"],
                "repos": ["OminousApp"],
                "allowed_repos": ["OminousApp", "oap-research-harness"],
            },
            "default": {
                "profiles": ["worker", "reviewer"],
                "repos": [],
                "allow_card_repos": True,
            },
        },
    }
}

LEGACY_CONFIG = {
    "kanban": {
        "board_defaults": {
            "cs": {
                "profiles": ["worker", "reviewer"],
                "skills": ["omni-cs-sandbox-workflow"],
                "docker_volumes": ["/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro"],
                "repo": "omni-pipeline",
                "allowed_repos": ["omni-pipeline"],
            },
        }
    }
}


def test_business_board_inherits_catalog_mount_and_blocks_cross_board():
    d = resolve_board_defaults("cs", "worker", config=CATALOG_CONFIG)
    assert d.skills == ("omni-cs-sandbox-workflow",)
    assert d.docker_volumes == ("/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro",)
    assert d.repo == "omni-pipeline"
    assert d.git_url == "https://github.com/Sin-Brothers-LLC/omni-pipeline.git"
    assert d.allowed_repos == ("omni-pipeline",)
    assert format_allowed_repos_env(d) == "omni-pipeline"

    # Dedicated legacy profiles stay untouched
    assert resolve_board_defaults("cs", "cs-worker", config=LEGACY_CONFIG).is_empty
    assert resolve_board_defaults("cs", "gm-cs", config=CATALOG_CONFIG).is_empty

    # Cross-board repo request on cs is strictly refused
    with pytest.raises(ValueError, match="not allowed on board 'cs'"):
        resolve_board_defaults("cs", "worker", task_repos=["OminousApp"], config=CATALOG_CONFIG)

    # Explicit empty repos=[] on a business board yields zero mounts + fail-closed fence
    isolated = resolve_board_defaults("cs", "worker", task_repos=[], config=CATALOG_CONFIG)
    assert isolated.docker_volumes == ()
    assert isolated.repo == ""
    assert isolated.allowed_repos == ()
    assert isolated.enforce_repo_fence is True
    assert format_allowed_repos_env(isolated) == NO_REPOS_SENTINEL


def test_flexible_default_board_is_default_deny_and_supports_per_card_grants():
    # Default (no repos granted): zero mounts + fail-closed __none__ fence
    empty = resolve_board_defaults("default", "worker", config=CATALOG_CONFIG)
    assert empty.docker_volumes == ()
    assert empty.repo == ""
    assert empty.allowed_repos == ()
    assert empty.enforce_repo_fence is True
    assert format_allowed_repos_env(empty) == NO_REPOS_SENTINEL

    # Single explicit repo granted by Mumu on default board
    single = resolve_board_defaults("default", "worker", task_repos=["KiwiiDev"], config=CATALOG_CONFIG)
    assert single.docker_volumes == ("/var/lib/nexus/repos/KiwiiDev.git:/repo/KiwiiDev.git:ro",)
    assert single.repo == "KiwiiDev"
    assert single.git_url == "https://github.com/Sin-Brothers-LLC/KiwiiDev.git"
    assert single.allowed_repos == ("KiwiiDev",)
    assert format_allowed_repos_env(single) == "KiwiiDev"

    # Multi-repo explicit grant (case-insensitive canonicalization)
    multi = resolve_board_defaults(
        "default", "reviewer", task_repos=["omni-pipeline", "kiwiidev"], config=CATALOG_CONFIG
    )
    assert multi.docker_volumes == (
        "/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro",
        "/var/lib/nexus/repos/KiwiiDev.git:/repo/KiwiiDev.git:ro",
    )
    assert multi.repo == "omni-pipeline"
    assert multi.allowed_repos == ("omni-pipeline", "KiwiiDev")
    assert format_allowed_repos_env(multi) == "omni-pipeline,KiwiiDev"

    # Unknown repo outside catalog is refused
    with pytest.raises(ValueError, match="not in kanban.repo_catalog"):
        resolve_board_defaults("default", "worker", task_repos=["secret-other-repo"], config=CATALOG_CONFIG)

    # Unmapped brand-new board is also default-deny when catalog exists
    unmapped = resolve_board_defaults("ops-adhoc", "worker", config=CATALOG_CONFIG)
    assert unmapped.docker_volumes == ()
    assert format_allowed_repos_env(unmapped) == NO_REPOS_SENTINEL


def test_merge_helpers_preserve_order_and_dedupe():
    assert merge_skills(["integrity", "omni-cs-sandbox-workflow"], ["omni-cs-sandbox-workflow", "sdlc-review"]) == [
        "integrity",
        "omni-cs-sandbox-workflow",
        "sdlc-review",
    ]
    merged = json.loads(
        merge_docker_volumes(
            json.dumps(["/a:/a:ro"]),
            ["/a:/a:ro", "/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro"],
        )
    )
    assert merged == ["/a:/a:ro", "/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro"]
    assert json.loads(merge_docker_volumes("not-json", ["/x:/x:ro"])) == ["/x:/x:ro"]


def test_build_kanban_policy_enforces_default_deny_and_card_repo_grants(tmp_path, monkeypatch):
    from contextlib import closing
    from types import SimpleNamespace
    from gateway.session_kanban import build_kanban_policy
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    root = tmp_path / "hermes_root"
    prof = root / "profiles" / "worker"
    prof.mkdir(parents=True)
    (root / "config.yaml").write_text(
        "kanban:\n"
        "  repo_catalog:\n"
        "    omni-pipeline:\n"
        "      docker_volumes:\n"
        "        - /var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro\n"
        "      git_url: https://github.com/Sin-Brothers-LLC/omni-pipeline.git\n"
        "    KiwiiDev:\n"
        "      docker_volumes:\n"
        "        - /var/lib/nexus/repos/KiwiiDev.git:/repo/KiwiiDev.git:ro\n"
        "      git_url: https://github.com/Sin-Brothers-LLC/KiwiiDev.git\n"
        "  board_defaults:\n"
        "    cs:\n"
        "      profiles: [worker, reviewer]\n"
        "      skills: [omni-cs-sandbox-workflow]\n"
        "      repos: [omni-pipeline]\n"
        "      allowed_repos: [omni-pipeline]\n"
        "    default:\n"
        "      profiles: [worker, reviewer]\n"
        "      repos: []\n"
        "      allow_card_repos: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    monkeypatch.setenv("HERMES_HOME", str(prof))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr("hermes_cli.profiles.resolve_profile_env", lambda name: str(prof))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    conn_stub = SimpleNamespace(
        native_owner=True,
        authority=SimpleNamespace(profile_id=str(prof)),
        actor=SimpleNamespace(profile_id=str(prof), capabilities={"session:create"}),
    )
    profile_cfg = {
        "model": {"default": "spark-box:deepseek-flash", "provider": "custom"},
        "platform_toolsets": {"cli": ["terminal"]},
    }

    # 1. Flexible default board with NO repos -> zero mounts + __none__ fence
    with closing(connect(board="default")) as conn:
        tid_none = kb.create_task(
            conn, title="Non-repo script", assignee="worker", board="default",
            workspace_kind="dir", workspace_path=str(workspace),
        )
        kb.recompute_ready(conn)
        c_none = kb.claim_task(conn, tid_none)
        default_db = str(kb.kanban_db_path(board="default"))
    p_none, _ = build_kanban_policy(
        conn_stub,
        {"board": "default", "task_id": tid_none, "run_id": c_none.current_run_id, "claim_lock": c_none.claim_lock, "db": default_db},
        profile_cfg,
    )
    k_none = json.loads(p_none.kanban_json)
    t_none = json.loads(p_none.terminal_json)
    assert k_none["allowed_repos"] == []
    assert k_none["allowed_repos_env"] == NO_REPOS_SENTINEL
    assert "repo" not in k_none
    assert json.loads(t_none.get("TERMINAL_DOCKER_VOLUMES") or "[]") == []

    # 2. Flexible default board with explicit 2-repo grant -> mounts ONLY those 2 repos
    with closing(connect(board="default")) as conn:
        tid_multi = kb.create_task(
            conn, title="Cross-repo audit", assignee="worker", board="default",
            repos=["omni-pipeline", "KiwiiDev"],
            workspace_kind="dir", workspace_path=str(workspace),
        )
        kb.recompute_ready(conn)
        c_multi = kb.claim_task(conn, tid_multi)
    p_multi, _ = build_kanban_policy(
        conn_stub,
        {"board": "default", "task_id": tid_multi, "run_id": c_multi.current_run_id, "claim_lock": c_multi.claim_lock, "db": default_db},
        profile_cfg,
    )
    k_multi = json.loads(p_multi.kanban_json)
    t_multi = json.loads(p_multi.terminal_json)
    assert k_multi["repo"] == "omni-pipeline"
    assert k_multi["allowed_repos"] == ["omni-pipeline", "KiwiiDev"]
    assert k_multi["allowed_repos_env"] == "omni-pipeline,KiwiiDev"
    assert json.loads(t_multi["TERMINAL_DOCKER_VOLUMES"]) == [
        "/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro",
        "/var/lib/nexus/repos/KiwiiDev.git:/repo/KiwiiDev.git:ro",
    ]

    # 3. Business board refuses cross-board repo right at create_task time
    kb.create_board("cs")
    with closing(connect(board="cs")) as conn:
        with pytest.raises(ValueError, match="not allowed on board 'cs'"):
            kb.create_task(
                conn, title="Illegal cross-board", assignee="worker", board="cs",
                repos=["KiwiiDev"], workspace_kind="dir", workspace_path=str(workspace),
            )
