"""The embedded dispatcher sleeps the REST of its interval, not the whole interval after tick work.

The Watchtower beat measures the gap between board-lock acquisitions against a fixed window; a
period of `interval + tick work` (the old behaviour) drifts past that window on any busy tick.
"""

import asyncio
from unittest.mock import MagicMock, patch

from gateway.run import GatewayRunner


def _run_one_tick_sleep_arg():
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner._restart_requested = False
    dispatcher = MagicMock()
    dispatcher.tick_once.return_value = []
    dispatcher.ready_nonempty.return_value = False
    delays = []

    async def fake_asyncio_sleep(_delay):
        return None

    async def stop_after_one_tick(interval):
        delays.append(interval)
        runner._running = False

    async def fake_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    # Two monotonic reads per loop: the tick's start, then the sleep computation 12s later.
    clock = {"t": 1000.0}

    def fake_monotonic():
        clock["t"] += 12.0
        return clock["t"]

    boot = (lambda: {"kanban": {}}, MagicMock(), {})
    with patch.object(runner, "_kanban_dispatcher_boot", return_value=boot), \
            patch("gateway.kanban_watchers._resolve_dispatcher_settings") as settings, \
            patch("gateway.kanban_watchers._KanbanDispatcher", return_value=dispatcher), \
            patch("gateway.kanban_watchers._kanban_dispatch_allowed", return_value=True), \
            patch("gateway.kanban_watchers._resolve_auto_decompose_settings", return_value=(False, 0)), \
            patch("gateway.kanban_watchers._to_thread_process_service", fake_to_thread), \
            patch("gateway.kanban_watchers.time.monotonic", fake_monotonic), \
            patch("hermes_cli.kanban_db_dispatch.reap_worker_zombies", return_value=[]), \
            patch("asyncio.sleep", fake_asyncio_sleep), \
            patch.object(runner, "_sleep_between_ticks", stop_after_one_tick), \
            patch.object(runner, "_release_kanban_dispatcher_lock", create=True):
        settings.return_value.interval = 60.0
        asyncio.run(runner._kanban_dispatcher_watcher())
    return delays


def test_dispatcher_sleeps_interval_minus_tick_work():
    delays = _run_one_tick_sleep_arg()
    assert len(delays) == 1
    assert 47.0 < delays[0] <= 48.5, delays
