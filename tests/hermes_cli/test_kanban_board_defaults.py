"""Unit tests for board-scoped Kanban resource defaults (skills, Nexus mounts, repo locks)."""

from __future__ import annotations

import json
from pathlib import Path

from hermes_cli.kanban_board_defaults import (
    merge_docker_volumes,
    merge_skills,
    resolve_board_defaults,
)


SAMPLE_CONFIG = {
    "kanban": {
        "board_defaults": {
            "cs": {
                "profiles": ["worker", "reviewer"],
                "skills": ["omni-cs-sandbox-workflow"],
                "docker_volumes": ["/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro"],
                "repo": "omni-pipeline",
                "allowed_repos": ["omni-pipeline"],
            },
            "oap": {
                "profiles": ["worker", "reviewer"],
                "skills": ["oap-sandbox-workflow"],
                "docker_volumes": ["/var/lib/nexus/repos/OminousApp.git:/repo/OminousApp.git:ro"],
                "repo": "OminousApp",
                "allowed_repos": ["OminousApp", "oap-research-harness"],
            },
        }
    }
}


def test_resolve_matches_shared_profiles_only():
    d = resolve_board_defaults("cs", "worker", config=SAMPLE_CONFIG)
    assert d.skills == ("omni-cs-sandbox-workflow",)
    assert d.docker_volumes == ("/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro",)
    assert d.repo == "omni-pipeline"
    assert d.allowed_repos == ("omni-pipeline",)

    # Existing dedicated profiles and non-configured boards stay untouched
    assert resolve_board_defaults("cs", "cs-worker", config=SAMPLE_CONFIG).is_empty
    assert resolve_board_defaults("cs", "gm-cs", config=SAMPLE_CONFIG).is_empty
    assert resolve_board_defaults("default", "worker", config=SAMPLE_CONFIG).is_empty
    assert resolve_board_defaults("personal", "worker", config=SAMPLE_CONFIG).is_empty


def test_resolve_multi_repo_board_and_root_config_lookup(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    prof = root / "profiles" / "worker"
    prof.mkdir(parents=True)
    (root / "config.yaml").write_text(
        "kanban:\n"
        "  board_defaults:\n"
        "    oap:\n"
        "      profiles: [worker, reviewer]\n"
        "      skills: [oap-sandbox-workflow]\n"
        "      docker_volumes:\n"
        "        - /var/lib/nexus/repos/OminousApp.git:/repo/OminousApp.git:ro\n"
        "      repo: OminousApp\n"
        "      allowed_repos: [OminousApp, oap-research-harness]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(prof))

    d = resolve_board_defaults("oap", "reviewer", config={})
    assert d.skills == ("oap-sandbox-workflow",)
    assert d.repo == "OminousApp"
    assert d.allowed_repos == ("OminousApp", "oap-research-harness")
    assert d.docker_volumes == ("/var/lib/nexus/repos/OminousApp.git:/repo/OminousApp.git:ro",)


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


def test_build_kanban_policy_injects_board_skills_volumes_and_repo(tmp_path, monkeypatch):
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
        "  board_defaults:\n"
        "    cs:\n"
        "      profiles: [worker, reviewer]\n"
        "      skills: [omni-cs-sandbox-workflow]\n"
        "      docker_image: nexus-python:latest\n"
        "      git_url: ssh://git@100.126.215.60:222/brainfogz/omni-pipeline.git\n"
        "      docker_volumes:\n"
        "        - /var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro\n"
        "      repo: omni-pipeline\n"
        "      allowed_repos: [omni-pipeline]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    monkeypatch.setenv("HERMES_HOME", str(prof))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr("hermes_cli.profiles.resolve_profile_env", lambda name: str(prof))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    kb.create_board("cs")
    with closing(connect(board="cs")) as conn:
        tid = kb.create_task(conn, title="Canary CS", assignee="worker", workspace_kind="dir", workspace_path=str(workspace))
        kb.recompute_ready(conn)
        claimed = kb.claim_task(conn, tid)
        db_path = str(kb.kanban_db_path(board="cs"))

    conn_stub = SimpleNamespace(
        native_owner=True,
        authority=SimpleNamespace(profile_id=str(prof)),
        actor=SimpleNamespace(profile_id=str(prof), capabilities={"session:create"}),
    )
    profile_cfg = {"model": {"default": "spark-box:deepseek-flash", "provider": "custom"}, "platform_toolsets": {"cli": ["terminal"]}}
    policy, _private = build_kanban_policy(
        conn_stub,
        {"board": "cs", "task_id": tid, "run_id": claimed.current_run_id, "claim_lock": claimed.claim_lock, "db": db_path},
        profile_cfg,
    )
    kctx = json.loads(policy.kanban_json)
    term = json.loads(policy.terminal_json)

    assert "omni-cs-sandbox-workflow" in kctx["skills"]
    assert kctx["repo"] == "omni-pipeline"
    assert kctx["git_url"] == "ssh://git@100.126.215.60:222/brainfogz/omni-pipeline.git"
    assert kctx["allowed_repos"] == ["omni-pipeline"]
    assert term["TERMINAL_DOCKER_IMAGE"] == "nexus-python:latest"
    assert term["TERMINAL_DOCKER_IMAGE_PINNED"] == "1"
    assert json.loads(term["TERMINAL_DOCKER_VOLUMES"]) == [
        "/var/lib/nexus/repos/omni-pipeline.git:/repo/omni-pipeline.git:ro"
    ]

