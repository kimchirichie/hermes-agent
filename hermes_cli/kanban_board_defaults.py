"""Board-scoped and per-card resource grants for isolated Kanban worker/reviewer profiles.

Reads declarative ``kanban.repo_catalog`` and ``kanban.board_defaults`` from the root
Hermes ``config.yaml`` (or an explicit config dict) so isolated shared profiles
(``worker`` and ``reviewer``) operate default-deny with zero repo visibility unless:

1. A dedicated business board (``cs``, ``ms``, ``oap``, ``kiwii``) grants its board
   default repo(s) and workflow skills, OR
2. An orchestrator explicitly grants specific repos on the card (``task_repos``)
   on a flexible board (such as ``default`` or ``personal``) or narrows a business
   card (including ``repos=[]`` for non-repo work in an empty isolated container).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

# Sentinel exported in HERMES_KANBAN_ALLOWED_REPOS when a fenced card has zero
# granted repositories, so credential plugins (e.g. mint-github-token) fail closed.
NO_REPOS_SENTINEL = "__none__"


@dataclass(frozen=True)
class BoardDefaults:
    skills: tuple[str, ...] = ()
    docker_volumes: tuple[str, ...] = ()
    docker_image: str = ""
    terminal_backend: str = ""
    git_url: str = ""
    repo: str = ""
    allowed_repos: tuple[str, ...] = ()
    enforce_repo_fence: bool = False

    @property
    def is_empty(self) -> bool:
        return not (
            self.skills
            or self.docker_volumes
            or self.docker_image
            or self.terminal_backend
            or self.git_url
            or self.repo
            or self.allowed_repos
            or self.enforce_repo_fence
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


def _load_kanban_section(config: Optional[Mapping[str, Any]] = None) -> Mapping[str, Any]:
    if isinstance(config, Mapping):
        kb = config.get("kanban")
        if isinstance(kb, Mapping) and (
            isinstance(kb.get("board_defaults"), Mapping)
            or isinstance(kb.get("repo_catalog"), Mapping)
        ):
            return kb
    try:
        from hermes_cli.config import read_user_config_raw

        root_cfg = read_user_config_raw(_root_config_path())
        kb = root_cfg.get("kanban") if isinstance(root_cfg, Mapping) else None
        if isinstance(kb, Mapping):
            return kb
    except Exception as exc:
        logger.debug("kanban board_defaults lookup skipped: %s", exc)
    return {}


def _lookup_catalog_entry(
    catalog: Mapping[str, Any], name: str
) -> tuple[str, Mapping[str, Any]] | None:
    if not catalog or not name:
        return None
    direct = catalog.get(name)
    if isinstance(direct, Mapping):
        return name, direct
    lower = name.lower()
    for key, val in catalog.items():
        if str(key).lower() == lower and isinstance(val, Mapping):
            return str(key), val
    return None


def _match_in_allowed(name: str, allowed: Sequence[str]) -> Optional[str]:
    lower = name.lower()
    for item in allowed:
        if item.lower() == lower:
            return item
    return None


def resolve_board_defaults(
    board: Optional[str],
    profile: Optional[str],
    *,
    task_repos: Optional[Sequence[str]] = None,
    config: Optional[Mapping[str, Any]] = None,
) -> BoardDefaults:
    """Return resource grants for ``(board, profile, task_repos)``.

    ``task_repos`` follows the same three-state semantics as ``task.skills``:
    - ``None``: inherit the board's default repo list (empty on flexible boards).
    - ``[]``: explicitly mount zero repos and fail-closed on repo tokens.
    - ``["repo", ...]``: orchestrator-granted repos, validated against the board's
      ``allowed_repos`` ceiling (or ``kanban.repo_catalog`` on flexible boards).
    """
    board_slug = str(board or "").strip().lower()
    profile_name = str(profile or "").strip().lower()
    if not board_slug or not profile_name:
        return BoardDefaults()

    kb_cfg = _load_kanban_section(config=config)
    table = kb_cfg.get("board_defaults") if isinstance(kb_cfg.get("board_defaults"), Mapping) else {}
    catalog = kb_cfg.get("repo_catalog") if isinstance(kb_cfg.get("repo_catalog"), Mapping) else {}
    entry = table.get(board_slug)

    entry_matches = False
    if isinstance(entry, Mapping):
        profiles = tuple(p.lower() for p in _str_tuple(entry.get("profiles")))
        entry_matches = (not profiles) or ("*" in profiles) or (profile_name in profiles)

    if not entry_matches:
        # Unmapped board or non-matching profile: only apply explicit per-card
        # repo grants if the caller passed task_repos, or enforce default-deny
        # on unmapped boards when a repo_catalog is configured for shared runners.
        if task_repos is None:
            if catalog and profile_name in ("worker", "reviewer"):
                return BoardDefaults(enforce_repo_fence=True)
            return BoardDefaults()
        requested = _str_tuple(task_repos)
        effective: list[str] = []
        volumes: list[str] = []
        primary_git_url = ""
        primary_image = ""
        for raw_repo in requested:
            cat = _lookup_catalog_entry(catalog, raw_repo)
            if catalog and cat is None:
                raise ValueError(
                    f"unknown repo {raw_repo!r}: not in kanban.repo_catalog "
                    f"(available: {sorted(str(k) for k in catalog)})"
                )
            canon = cat[0] if cat else raw_repo
            if canon not in effective:
                effective.append(canon)
            if cat:
                for vol in _str_tuple(cat[1].get("docker_volumes")):
                    if vol not in volumes:
                        volumes.append(vol)
                if not primary_git_url:
                    primary_git_url = str(cat[1].get("git_url") or "").strip()
                if not primary_image:
                    primary_image = str(cat[1].get("docker_image") or "").strip()
        return BoardDefaults(
            docker_volumes=tuple(volumes),
            docker_image=primary_image,
            git_url=primary_git_url,
            repo=effective[0] if effective else "",
            allowed_repos=tuple(effective),
            enforce_repo_fence=True,
        )

    assert isinstance(entry, Mapping)
    skills = _str_tuple(entry.get("skills"))
    terminal_backend = str(entry.get("terminal_backend") or "").strip()
    board_docker_image = str(entry.get("docker_image") or "").strip()
    board_git_url = str(entry.get("git_url") or "").strip()
    board_volumes = _str_tuple(entry.get("docker_volumes"))
    allow_card_repos = bool(entry.get("allow_card_repos"))

    # Board default repos: prefer explicit ``repos`` list, else legacy ``repo``.
    if "repos" in entry:
        board_repos = _str_tuple(entry.get("repos"))
    else:
        legacy_repo = str(entry.get("repo") or "").strip()
        board_repos = (legacy_repo,) if legacy_repo else ()

    board_allowed = _str_tuple(entry.get("allowed_repos"))
    if not board_allowed and board_repos and not allow_card_repos:
        board_allowed = board_repos
    elif board_repos and board_allowed:
        for r in board_repos:
            if _match_in_allowed(r, board_allowed) is None:
                board_allowed = (r, *board_allowed)

    if task_repos is None:
        effective_repos = board_repos
        effective_allowed = board_allowed if effective_repos else ()
    else:
        requested = _str_tuple(task_repos)
        validated: list[str] = []
        for raw_repo in requested:
            if board_allowed:
                matched = _match_in_allowed(raw_repo, board_allowed)
                if matched is None:
                    raise ValueError(
                        f"repo {raw_repo!r} is not allowed on board {board_slug!r} "
                        f"(allowed: {list(board_allowed)})"
                    )
                canon = matched
            elif allow_card_repos:
                cat = _lookup_catalog_entry(catalog, raw_repo)
                if catalog and cat is None:
                    raise ValueError(
                        f"unknown repo {raw_repo!r}: not in kanban.repo_catalog "
                        f"(available: {sorted(str(k) for k in catalog)})"
                    )
                canon = cat[0] if cat else raw_repo
            else:
                raise ValueError(
                    f"board {board_slug!r} does not permit per-card repo grants (requested: {raw_repo!r})"
                )
            if canon not in validated:
                validated.append(canon)
        effective_repos = tuple(validated)
        effective_allowed = effective_repos

    volumes: list[str] = []
    catalog_git_url = ""
    catalog_image = ""
    for repo_name in effective_repos:
        cat = _lookup_catalog_entry(catalog, repo_name)
        if cat:
            for vol in _str_tuple(cat[1].get("docker_volumes")):
                if vol not in volumes:
                    volumes.append(vol)
            if not catalog_git_url:
                catalog_git_url = str(cat[1].get("git_url") or "").strip()
            if not catalog_image:
                catalog_image = str(cat[1].get("docker_image") or "").strip()

    # Preserve board-level docker_volumes for legacy configs without repo_catalog,
    # while ensuring an explicit empty task_repos=[] mounts zero repo volumes.
    if board_volumes and (task_repos is None or (effective_repos and not volumes)):
        for vol in board_volumes:
            if vol not in volumes:
                volumes.append(vol)

    primary_repo = effective_repos[0] if effective_repos else ""
    if not primary_repo:
        effective_git_url = ""
    elif board_git_url and (task_repos is None or primary_repo in board_repos):
        effective_git_url = board_git_url
    else:
        effective_git_url = catalog_git_url

    effective_image = board_docker_image or catalog_image

    return BoardDefaults(
        skills=skills,
        docker_volumes=tuple(volumes),
        docker_image=effective_image,
        terminal_backend=terminal_backend,
        git_url=effective_git_url,
        repo=primary_repo,
        allowed_repos=effective_allowed,
        enforce_repo_fence=True,
    )


def format_allowed_repos_env(defaults: BoardDefaults) -> Optional[str]:
    """Format ``HERMES_KANBAN_ALLOWED_REPOS`` value (``__none__`` when fenced empty)."""
    if defaults.allowed_repos:
        return ",".join(defaults.allowed_repos)
    if defaults.enforce_repo_fence:
        return NO_REPOS_SENTINEL
    return None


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
                items.extend(str(v).strip() for v in parsed if str(v).strip())
        except json.JSONDecodeError:
            pass
    elif isinstance(existing_raw, (list, tuple)):
        items.extend(str(v).strip() for v in existing_raw if str(v).strip())

    seen = set(items)
    for vol in extra:
        s = str(vol or "").strip()
        if s and s not in seen:
            seen.add(s)
            items.append(s)
    return json.dumps(items)
