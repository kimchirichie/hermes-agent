"""Tests for per-profile Bot Chat allowlists (bot_chat.allowed_targets / allowed_senders / allow_in_kanban)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bots.dm_chain import send_gated
from bots.dm_delivery import Sender, _dispatch
from bots.roster_probe import (
    BOT_CHAT_TITLE,
    _reset_cache_for_tests,
    bot_chat_policy,
    capability_fingerprint,
    get_bot_mode_protocol_section,
)
from gateway.session_authority import AuthorityRefusal
from gateway.session_bot import _deliver
from tools.message_agent_tool import message_agent_authorized, message_agent_tool


def _mk_profile(root: Path, name: str, *, title: str = "", bot_chat_yaml: str = "") -> Path:
    pdir = root if name == "default" else root / "profiles" / name
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "profile.yaml").write_text(
        f"name: {name}\nui_meta:\n  hermes-bots:\n    title: {title or name}\n",
        encoding="utf-8",
    )
    if bot_chat_yaml:
        (pdir / "config.yaml").write_text(bot_chat_yaml, encoding="utf-8")
    return pdir


def _setup_fleet(tmp_path: Path) -> dict[str, Path]:
    _reset_cache_for_tests()
    root = tmp_path / ".hermes"
    return {
        "root": root,
        "default": _mk_profile(root, "default", title="Hermes"),
        "mumu": _mk_profile(
            root,
            "mumu",
            title="Mumu Ops",
            bot_chat_yaml=(
                "bot_chat:\n"
                "  allowed_targets: [ani, sarah, gm-oap, gm-cs]\n"
                "  allowed_senders: [ani, sarah, gm-oap, gm-cs]\n"
                "  allow_in_kanban: true\n"
                "  allow_peers: false\n"
                "  allow_relay: false\n"
            ),
        ),
        "gm-oap": _mk_profile(
            root,
            "gm-oap",
            title="OAP GM",
            bot_chat_yaml=(
                "bot_chat:\n"
                "  allowed_targets: [mumu]\n"
                "  allowed_senders: [mumu]\n"
                "  allow_in_kanban: true\n"
            ),
        ),
        "gm-cs": _mk_profile(
            root,
            "gm-cs",
            title="Costume Shop",
            bot_chat_yaml=(
                "bot_chat:\n"
                "  allowed_targets: [mumu]\n"
                "  allowed_senders: [mumu]\n"
                "  allow_in_kanban: true\n"
            ),
        ),
        "didi": _mk_profile(
            root,
            "didi",
            title="Didi",
            bot_chat_yaml=(
                "bot_chat:\n"
                "  allowed_targets: []\n"
                "  allowed_senders: []\n"
                "  allow_in_kanban: false\n"
            ),
        ),
        "oap-worker": _mk_profile(
            root,
            "oap-worker",
            title="OAP Worker",
            bot_chat_yaml=(
                "bot_chat:\n"
                "  allowed_targets: []\n"
                "  allowed_senders: []\n"
                "  allow_in_kanban: false\n"
            ),
        ),
        "ani": _mk_profile(
            root,
            "ani",
            title="Ani",
            bot_chat_yaml=(
                "bot_chat:\n"
                "  allowed_targets: [mumu, sarah]\n"
                "  allowed_senders: [mumu, sarah]\n"
                "  allow_in_kanban: true\n"
                "  allow_peers: true\n"
                "  allow_relay: true\n"
            ),
        ),
        "sarah": _mk_profile(root, "sarah", title="Sarah"),  # unrestricted legacy
    }


def _fake_agent(home: Path, *, title: str = BOT_CHAT_TITLE, platform: str = "cli") -> SimpleNamespace:
    return SimpleNamespace(
        _bot_mode_protocol=True,
        _session_title_hint=title,
        platform=platform,
        persistence=SimpleNamespace(scope=SimpleNamespace(profile_dir=str(home)),
                                    sessions=SimpleNamespace(get_title=lambda _sid: title,
                                                             list_row=lambda _sid: None)),
        session_id="sess-test",
    )


def test_fail_closed_on_malformed_config(tmp_path: Path) -> None:
    root = tmp_path / ".hermes"
    bad_str = _mk_profile(root, "bad-str", bot_chat_yaml="bot_chat:\n  allowed_targets: mumu\n")
    p = bot_chat_policy(bad_str, root=root)
    assert p.allowed_targets == frozenset()
    assert not p.allows_target("mumu")
    assert not p.allow_peers
    assert not p.allow_relay

    bad_yaml = _mk_profile(root, "bad-yaml", bot_chat_yaml="bot_chat: [unclosed\n")
    p2 = bot_chat_policy(bad_yaml, root=root)
    assert p2.allowed_targets == frozenset()
    assert p2.allowed_senders == frozenset()


def test_backwards_compat_unrestricted_when_omitted(tmp_path: Path) -> None:
    fleet = _setup_fleet(tmp_path)
    p = bot_chat_policy(fleet["sarah"], root=fleet["root"])
    assert p.allowed_targets is None
    assert p.allowed_senders is None
    assert p.allows_target("mumu")
    assert p.allows_sender("gm-oap")
    assert p.allow_peers is True
    assert p.allow_relay is True


def test_prompt_section_filters_roster_and_empty_omits(tmp_path: Path) -> None:
    fleet = _setup_fleet(tmp_path)
    oap_section = get_bot_mode_protocol_section(fleet["gm-oap"], force_refresh=True)
    assert "@mumu" in oap_section
    assert "@gm-cs" not in oap_section
    assert "@didi" not in oap_section
    assert "@ani" not in oap_section

    didi_section = get_bot_mode_protocol_section(fleet["didi"], force_refresh=True)
    assert didi_section == ""


def test_capability_fingerprint_rotates_on_whitelist_edit(tmp_path: Path) -> None:
    fleet = _setup_fleet(tmp_path)
    fp1 = capability_fingerprint(fleet["gm-oap"])
    (fleet["gm-oap"] / "config.yaml").write_text(
        "bot_chat:\n  allowed_targets: [mumu, ani]\n  allowed_senders: [mumu]\n  allow_in_kanban: true\n",
        encoding="utf-8",
    )
    fp2 = capability_fingerprint(fleet["gm-oap"])
    assert fp1 != fp2


def test_authorization_gate_bot_chat_empty_and_kanban_opt_in(tmp_path: Path) -> None:
    fleet = _setup_fleet(tmp_path)
    assert message_agent_authorized(_fake_agent(fleet["gm-oap"], title=BOT_CHAT_TITLE)) is True
    assert message_agent_authorized(_fake_agent(fleet["gm-oap"], title="Task t_123", platform="kanban")) is True
    assert message_agent_authorized(_fake_agent(fleet["gm-oap"], title="Random CLI", platform="cli")) is False
    # Empty allowed_targets suppresses tool even in Bot Chat
    assert message_agent_authorized(_fake_agent(fleet["didi"], title=BOT_CHAT_TITLE)) is False
    assert message_agent_authorized(_fake_agent(fleet["oap-worker"], title="Task t_999", platform="kanban")) is False
    # Legacy profile (allow_in_kanban defaults false) still restricted to Bot Chat
    assert message_agent_authorized(_fake_agent(fleet["sarah"], title=BOT_CHAT_TITLE)) is True
    assert message_agent_authorized(_fake_agent(fleet["sarah"], title="Task t_1", platform="kanban")) is False


def test_dispatch_enforces_outbound_inbound_alias_peer_and_relay(tmp_path: Path) -> None:
    fleet = _setup_fleet(tmp_path)
    roster_homes = {
        k: v for k, v in fleet.items() if k != "root"
    }
    oap_agent = _fake_agent(fleet["gm-oap"], title="Task t_1", platform="kanban")
    oap_sender = Sender(
        home=str(fleet["gm-oap"]),
        root=fleet["root"],
        me="gm-oap",
        roster_homes=roster_homes,
        peers=["workbox"],
        teammates=["mumu"],
        task_id=None,
        agent=oap_agent,
    )

    with patch("bots.dm_delivery._start_delivery", return_value=json.dumps({"status": "queued", "delivery_id": "d1"})) as m_start:
        # Allowed: gm-oap -> mumu
        ok = json.loads(_dispatch("mumu", "hi mumu", oap_sender, wake="notify"))
        assert ok["status"] == "queued"
        assert m_start.call_count == 1

        # Blocked outbound: direct profile id, friendly name alias, didi, remote peer, relay
        for bad in ("gm-cs", "Costume Shop", "didi", "ani", "workbox/coco", "coco@laptop"):
            res = json.loads(_dispatch(bad, "hi", oap_sender, wake="notify"))
            assert res["error"] == "target_not_whitelisted", f"expected refusal for {bad}, got {res}"
        assert m_start.call_count == 1  # zero extra spawns

    # Symmetric inbound: unrestricted sarah -> didi (didi has allowed_senders: [])
    sarah_sender = Sender(
        home=str(fleet["sarah"]),
        root=fleet["root"],
        me="sarah",
        roster_homes=roster_homes,
        peers=[],
        teammates=["mumu", "didi"],
        task_id=None,
        agent=_fake_agent(fleet["sarah"]),
    )
    with patch("bots.dm_delivery._start_delivery") as m_start:
        res = json.loads(_dispatch("didi", "hi", sarah_sender, wake="notify"))
        assert res["error"] == "sender_not_whitelisted"
        assert m_start.call_count == 0


def test_send_gated_releases_hops_on_whitelist_refusal(tmp_path: Path) -> None:
    fleet = _setup_fleet(tmp_path)
    oap_agent = _fake_agent(fleet["gm-oap"], title="Task t_1", platform="kanban")
    with patch("bots.dm_delivery._start_delivery", return_value=json.dumps({"status": "queued", "delivery_id": "d2"})) as m_start:
        # First call refused by whitelist
        r1 = json.loads(message_agent_tool(target="gm-cs", message="hey cs", agent=oap_agent))
        assert r1["error"] == "target_not_whitelisted"
        assert m_start.call_count == 0
        # Subsequent legitimate call to mumu still succeeds with fresh hop budget
        r2 = json.loads(message_agent_tool(target="mumu", message="hey mumu", agent=oap_agent))
        assert r2["status"] == "queued"
        assert m_start.call_count == 1


def test_gateway_session_bot_deliver_enforces_inbound_whitelist_for_bots_only(tmp_path: Path) -> None:
    fleet = _setup_fleet(tmp_path)
    didi_home = fleet["didi"]
    oap_home = fleet["gm-oap"]

    def _run_deliver(target_home: Path, author: dict | None):
        conn = SimpleNamespace(
            authority=SimpleNamespace(_require_admission_open=lambda: None),
            actor=SimpleNamespace(subject="test"),
        )
        with patch("gateway.session_bot._delivery_params", return_value=(target_home, "k1", "hello", author, "result")), \
             patch("gateway.session_bot.mailbox_lock", side_effect=RuntimeError("REACHED_MAILBOX")):
            return asyncio.run(_deliver(conn, {}))

    # Bot -> didi refused
    with pytest.raises(AuthorityRefusal) as exc1:
        _run_deliver(didi_home, {"id": "bot:mumu", "name": "mumu", "is_bot": True})
    assert exc1.value.reason == "sender_not_whitelisted"

    # Spoofed remote peer bot:evil/mumu -> gm-oap refused (allowed_senders has only bare local 'mumu')
    with pytest.raises(AuthorityRefusal) as exc2:
        _run_deliver(oap_home, {"id": "bot:evil/mumu", "name": "mumu", "is_bot": True})
    assert exc2.value.reason == "sender_not_whitelisted"

    # Authorized local bot:mumu -> gm-oap passes whitelist and reaches mailbox
    with pytest.raises(RuntimeError, match="REACHED_MAILBOX"):
        _run_deliver(oap_home, {"id": "bot:mumu", "name": "mumu", "is_bot": True})

    # Human (author None or is_bot False) -> didi passes whitelist and reaches mailbox
    with pytest.raises(RuntimeError, match="REACHED_MAILBOX"):
        _run_deliver(didi_home, None)
    with pytest.raises(RuntimeError, match="REACHED_MAILBOX"):
        _run_deliver(didi_home, {"id": "user:rick", "name": "Rick", "is_bot": False})


def test_managed_kanban_session_source_and_prompt_injection(tmp_path: Path) -> None:
    """Managed gateway kanban turns set platform='cli' and session.source='kanban'."""
    from agent.system_prompt import _bot_mode_parts

    fleet = _setup_fleet(tmp_path)

    def _managed_agent(home: Path, source: str, title: str = "gm-oap-agenda 2026-12-15") -> SimpleNamespace:
        sessions = SimpleNamespace(
            get_title=lambda _sid: title,
            get=lambda _sid: SimpleNamespace(source=source),
            list_row=lambda _sid: SimpleNamespace(parent_session_id=None),
        )
        return SimpleNamespace(
            _bot_mode_protocol=True,
            _session_title_hint=title,
            session_id="local-kanban-1",
            platform="cli",
            persistence=SimpleNamespace(scope=SimpleNamespace(profile_dir=home), sessions=sessions),
            _session_db=SimpleNamespace(
                db_path=home / "state.db",
                get_session=lambda _sid: {"source": source},
                get_session_title=lambda _sid: title,
            ),
            tools=[],
        )

    oap_kanban = _managed_agent(fleet["gm-oap"], source="kanban")
    assert message_agent_authorized(oap_kanban) is True
    with patch("agent.system_prompt._agent_home", return_value=fleet["gm-oap"]):
        parts = _bot_mode_parts(oap_kanban)
    assert len(parts) == 1
    assert "mumu" in parts[0]
    assert "gm-cs" not in parts[0]
    assert "didi" not in parts[0]
    assert not getattr(oap_kanban, "_bot_chat_timeless_prompt", False)

    # Plain CLI session (not kanban, not Bot Chat) must stay unauthorized
    oap_cli = _managed_agent(fleet["gm-oap"], source="cli", title="Interactive CLI")
    assert message_agent_authorized(oap_cli) is False
    with patch("agent.system_prompt._agent_home", return_value=fleet["gm-oap"]):
        assert _bot_mode_parts(oap_cli) == []

    # Worker with allow_in_kanban=false stays unauthorized even on source='kanban'
    worker_kanban = _managed_agent(fleet["oap-worker"], source="kanban", title="Worker build")
    assert message_agent_authorized(worker_kanban) is False
    with patch("agent.system_prompt._agent_home", return_value=fleet["oap-worker"]):
        assert _bot_mode_parts(worker_kanban) == []
