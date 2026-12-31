"""Board-scoped resource defaults for shared Kanban worker and reviewer profiles.

Reads declarative ``kanban.board_defaults`` from the root Hermes ``config.yaml``
(or an explicit config dict) so shared profiles like ``worker`` and ``reviewer``
receive each business board's workflow skills, read-only Nexus bare-repo mount,
and allowed GitHub repository fence automatically at dispatch time.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BoardDefaults:
    skills: tuple[str, ...] = ()
    docker_volumes: tuple[str, ...] = ()
    docker_image: str = ""
    git_url: str = ""
    repo: str = ""
    allowed_repos: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (
            self.skills
            or self.docker_volumes
            or self.docker_image
            or self.git_url
            or self.repo
            or self.allowed_repos
        )


def _str_tuple(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, str):
        val = raw.strip()
        return (val,) if val else ()
    if isinstance(raw, (list, tuple)):
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return tuple(out)
    return ()


def _root_config_path() -> Path:
    from hermes_constants import get_hermes_home

    home = Path(get_hermes_home()).resolve()
    if home.parent.name == "profiles":
        return home.parent.parent / "config.yaml"
    return home / "config.yaml"


def _load_board_defaults_map(config: Optional[Mapping[str, Any]] = None) -> Mapping[str, Any]:
    if isinstance(config, Mapping):
        kb = config.get("kanban")
        if isinstance(kb, Mapping) and isinstance(kb.get("board_defaults"), Mapping):
            return kb["board_defaults"]
    try:
        from hermes_cli.config import read_user_config_raw

        root_cfg = read_user_config_raw(_root_config_path())
        kb = root_cfg.get("kanban") if isinstance(root_cfg, Mapping) else None
        if isinstance(kb, Mapping) and isinstance(kb.get("board_defaults"), Mapping):
            return kb["board_defaults"]
    except Exception as exc:
        logger.debug("kanban board_defaults lookup skipped: %s", exc)
    return {}


def resolve_board_defaults(
    board: Optional[str],
    profile: Optional[str],
    *,
    config: Optional[Mapping[str, Any]] = None,
) -> BoardDefaults:
    """Return board-scoped defaults for ``(board, profile)``, or empty ``BoardDefaults``."""
    board_slug = str(board or "").strip().lower()
    profile_name = str(profile or "").strip().lower()
    if not board_slug or not profile_name:
        return BoardDefaults()

    table = _load_board_defaults_map(config=config)
    entry = table.get(board_slug)
    if not isinstance(entry, Mapping):
        return BoardDefaults()

    profiles = tuple(p.lower() for p in _str_tuple(entry.get("profiles")))
    if profiles and "*" not in profiles and profile_name not in profiles:
        return BoardDefaults()

    skills = _str_tuple(entry.get("skills"))
    docker_volumes = _str_tuple(entry.get("docker_volumes"))
    docker_image = str(entry.get("docker_image") or "").strip()
    git_url = str(entry.get("git_url") or "").strip()
    repo = str(entry.get("repo") or "").strip()
    allowed_repos = _str_tuple(entry.get("allowed_repos"))
    if not allowed_repos and repo:
        allowed_repos = (repo,)
    if not repo and allowed_repos:
        repo = allowed_repos[0]
    elif repo and repo not in allowed_repos:
        allowed_repos = (repo, *allowed_repos)

    return BoardDefaults(
        skills=skills,
        docker_volumes=docker_volumes,
        docker_image=docker_image,
        git_url=git_url,
        repo=repo,
        allowed_repos=allowed_repos,
    )


def merge_skills(existing: Optional[Sequence[str]], extra: Sequence[str]) -> list[str]:
    """Append ``extra`` skills onto ``existing`` preserving order without duplicates."""
    return list(dict.fromkeys([*(existing or ()), *extra]))


def merge_docker_volumes(existing_raw: Any, extra: Sequence[str]) -> str:
    """Merge ``extra`` Docker volume specs into a JSON-list env value."""
    items: list[str] = []
    if isinstance(existing_raw, str) and existing_raw.strip():
        try:
            parsed = json.loads(existing_raw)
            if isinstance(parsed, list):
                items.extend(str(v).strip() for v in parsed if str(v or "").strip())
        except json.JSONDecodeError:
            logger.warning("Ignoring malformed TERMINAL_DOCKER_VOLUMES during board merge: %r", existing_raw)
    elif isinstance(existing_raw, (list, tuple)):
        items.extend(str(v).strip() for v in existing_raw if str(v or "").strip())

    seen = set(items)
    for spec in extra:
        s = str(spec or "").strip()
        if s and s not in seen:
            seen.add(s)
            items.append(s)
    return json.dumps(items)
