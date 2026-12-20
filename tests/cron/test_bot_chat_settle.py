"""A Bot Chat delivery receipt that reaches a terminal state settles the cron run that queued it.

Inline Bot Chat deliveries (``no_agent`` script jobs) book ``last_status=delivery_queued`` /
ledger ``delivery_outcome=queued`` at run time; the target owner settles the turn later on its
receipt file. ``cron.bot_chat_settle.settle_bot_chat_deliveries`` (every tick) writes that
outcome back onto the job and the execution row, fenced on the exact receipt ids.
"""
import json
from pathlib import Path

import cron.jobs as J
from bots import live_delivery as mailbox
from cron import bot_chat_settle as settle
from cron import executions
from cron import scheduler as S
from cron import scheduler_authority


def _home(tmp_path, monkeypatch, name="home"):
    home = (tmp_path / name).resolve()
    (home / "cron").mkdir(parents=True)
    (home / "scripts").mkdir(parents=True)
    (home / "scripts" / "fire.sh").write_text("#!/bin/sh\necho fired\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    for attr, value in (("HERMES_DIR", home), ("CRON_DIR", home / "cron"),
                        ("JOBS_FILE", home / "cron" / "jobs.json"),
                        ("OUTPUT_DIR", home / "cron" / "output")):
        monkeypatch.setattr(J, attr, value)
    return home


def _write_receipt(home: Path, delivery_id: str, status: str, **extra) -> None:
    record = dict(
        id=delivery_id, delivery_id=delivery_id, status=status, message="payload",
        profile_home=str(home), session_id="local-bot", admission_id="adm-" + delivery_id[:8],
        owner=dict(profile_home=str(home), session_id="local-bot", lease_id="l1",
                   live_session_id="local-bot"),
        created_at=1, sequence=1, reply="", error="", reason="",
    )
    record.update(extra)
    with mailbox._locked(home) as root:
        mailbox._write(root / f"{delivery_id}.json", record)


def _queued_job(home: Path, *, target="bot-chat:(own)", receipt_status="queued",
                job_status="delivery_queued", receipt_home=None, run_success=True,
                **receipt_extra):
    """A job whose latest run queued an inline Bot Chat delivery under its derived receipt id."""
    job = J.create_job(prompt=None, schedule="every 1h", name="standup-deck", script="fire.sh",
                       no_agent=True, deliver=target)
    execution = executions.create_execution(job["id"], source="builtin")
    executions.finish_execution(execution["id"], success=run_success, delivery_outcome="queued")
    target_home = receipt_home or home
    key = settle._receipt_key(home.resolve(), job["id"], execution["id"], target_home)
    if receipt_status is not None:
        _write_receipt(target_home, key, receipt_status, **receipt_extra)
    job.update(last_status=job_status, last_run_at=J._hermes_now().isoformat(),
               last_delivery_queued={target: {"status": "queued", "delivery_id": key}})
    J.save_jobs([job])
    return job, execution["id"], key


def test_queued_receipt_waits_then_settled_receipt_settles_job_and_ledger(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    job, execution_id, key = _queued_job(home)

    assert settle.settle_bot_chat_deliveries() == 0
    stored = J.get_job(job["id"])
    assert (stored["last_status"], stored["last_delivery_queued"]) == (
        "delivery_queued", {"bot-chat:(own)": {"status": "queued", "delivery_id": key}})
    assert executions.get_execution(execution_id)["delivery_outcome"] == "queued"

    _write_receipt(home, key, "settled", reply="done")
    assert settle.settle_bot_chat_deliveries() == 1
    stored = J.get_job(job["id"])
    assert stored["last_status"] == "ok"
    assert stored["last_delivery_queued"] is None
    assert stored["last_delivery_error"] is None
    assert executions.get_execution(execution_id)["delivery_outcome"] == "delivered"
    assert settle.settle_bot_chat_deliveries() == 0  # idempotent: nothing left booked


def test_failed_receipt_books_delivery_failed_with_the_receipt_reason(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    job, execution_id, _key = _queued_job(home, receipt_status="failed", error="owner refused the turn")

    assert settle.settle_bot_chat_deliveries() == 1
    stored = J.get_job(job["id"])
    assert stored["last_status"] == "delivery_failed"
    assert "bot-chat:(own) failed" in stored["last_delivery_error"]
    assert "owner refused the turn" in stored["last_delivery_error"]
    assert stored["last_delivery_queued"] is None
    assert executions.get_execution(execution_id)["delivery_outcome"] == "failed"


def test_cancelled_and_ambiguous_receipts_never_read_as_delivered(tmp_path, monkeypatch):
    for status in ("cancelled", "ambiguous"):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / status))
        home = _home(tmp_path, monkeypatch, name=status)
        job, execution_id, _key = _queued_job(home, receipt_status=status, reason=f"why {status}")

        assert settle.settle_bot_chat_deliveries() == 1
        assert J.get_job(job["id"])["last_status"] == "delivery_failed"
        assert executions.get_execution(execution_id)["delivery_outcome"] == "failed"


def test_receipt_of_an_older_run_cannot_settle_a_newer_queued_run(tmp_path, monkeypatch):
    """The job books the newest run's receipt id; an older settled receipt must not touch it."""
    home = _home(tmp_path, monkeypatch)
    job, first_execution, first_key = _queued_job(home)
    _write_receipt(home, first_key, "settled", reply="done")
    second = executions.create_execution(job["id"], source="builtin")
    executions.finish_execution(second["id"], success=True, delivery_outcome="queued")
    second_key = settle._receipt_key(home.resolve(), job["id"], second["id"], home.resolve())
    _write_receipt(home, second_key, "queued")
    stored = J.get_job(job["id"])
    stored["last_delivery_queued"] = {"bot-chat:(own)": {"status": "queued", "delivery_id": second_key}}
    J.save_jobs([stored])

    assert settle.settle_bot_chat_deliveries() == 0
    assert J.get_job(job["id"])["last_status"] == "delivery_queued"
    assert executions.get_execution(first_execution)["delivery_outcome"] == "queued"


def test_a_newer_run_booking_during_the_sweep_is_not_clobbered(tmp_path, monkeypatch):
    """The write-back is fenced on the exact receipt ids read from the job: a run that queued a
    new delivery between the read and the write keeps its own queued state."""
    home = _home(tmp_path, monkeypatch)
    job, execution_id, _key = _queued_job(home, receipt_status="settled")
    newer_key = "f" * 64
    real_match = settle._matching_execution

    def replaced(*args, **kwargs):
        stored = J.get_job(job["id"])
        assert stored is not None
        stored["last_delivery_queued"] = {"bot-chat:(own)": {"status": "queued", "delivery_id": newer_key}}
        J.save_jobs([stored])
        return real_match(*args, **kwargs)

    monkeypatch.setattr(settle, "_matching_execution", replaced)
    assert settle.settle_bot_chat_deliveries() == 0
    stored = J.get_job(job["id"])
    assert stored is not None
    assert stored["last_status"] == "delivery_queued"
    assert stored["last_delivery_queued"] == {"bot-chat:(own)": {"status": "queued", "delivery_id": newer_key}}
    assert executions.get_execution(execution_id)["delivery_outcome"] == "delivered"


def test_an_errored_run_keeps_its_status_and_clears_the_queued_notice(tmp_path, monkeypatch):
    """A failed run whose failure notice was queued keeps ``error``; only the queue state clears."""
    home = _home(tmp_path, monkeypatch)
    job, execution_id, _key = _queued_job(home, job_status="error", receipt_status="settled")

    assert settle.settle_bot_chat_deliveries() == 1
    stored = J.get_job(job["id"])
    assert stored["last_status"] == "error"
    assert stored["last_delivery_queued"] is None
    assert executions.get_execution(execution_id)["delivery_outcome"] == "delivered"


def test_cross_profile_receipt_is_read_from_the_target_profile(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    target_home = (tmp_path / "profiles" / "ani").resolve()
    target_home.mkdir(parents=True)
    from hermes_cli import profiles

    monkeypatch.setattr(profiles, "get_profile_dir", lambda name: target_home)
    job, execution_id, _key = _queued_job(home, target="bot-chat:ani", receipt_status="settled",
                                          receipt_home=target_home)

    assert settle.settle_bot_chat_deliveries() == 1
    assert J.get_job(job["id"])["last_status"] == "ok"
    assert executions.get_execution(execution_id)["delivery_outcome"] == "delivered"


def test_unreadable_receipt_leaves_only_its_job_queued(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    broken, broken_execution, broken_key = _queued_job(home, receipt_status=None)
    with mailbox._locked(home) as root:
        (root / f"{broken_key}.json").write_text("{not json", encoding="utf-8")
    good = J.create_job(prompt=None, schedule="every 1h", name="other", script="fire.sh",
                        no_agent=True, deliver="bot-chat:(own)")
    good_exec = executions.create_execution(good["id"], source="builtin")
    executions.finish_execution(good_exec["id"], success=True, delivery_outcome="queued")
    good_key = settle._receipt_key(home.resolve(), good["id"], good_exec["id"], home.resolve())
    _write_receipt(home, good_key, "settled")
    jobs = J.load_jobs()
    for stored in jobs:
        if stored["id"] == good["id"]:
            stored.update(last_status="delivery_queued",
                          last_delivery_queued={"bot-chat:(own)": {"status": "queued",
                                                                   "delivery_id": good_key}})
    J.save_jobs(jobs)

    assert settle.settle_bot_chat_deliveries() == 1
    assert J.get_job(broken["id"])["last_status"] == "delivery_queued"
    assert executions.get_execution(broken_execution)["delivery_outcome"] == "queued"
    assert J.get_job(good["id"])["last_status"] == "ok"
    assert executions.get_execution(good_exec["id"])["delivery_outcome"] == "delivered"


def test_a_failed_failure_notice_never_queues_a_second_notice(tmp_path, monkeypatch):
    """A queued failure notice (diagnostic receipt) that failed records the failure and stops.

    ``record_delivery_result`` is told the send was a failure notice, so it never opens an
    incident or queues another delivery-failure notice for it.
    """
    from cron import delivery_outcome

    calls = []
    monkeypatch.setattr(delivery_outcome, "record_delivery_result",
                        lambda job, execution_id, error, **kwargs: calls.append(
                            (job["id"], execution_id, error, kwargs)))
    home = _home(tmp_path, monkeypatch)
    job, execution_id, _key = _queued_job(
        home, job_status="error", receipt_status="failed", error="owner refused the turn",
        notification_category="diagnostic", run_success=False)

    assert settle.settle_bot_chat_deliveries() == 1
    stored = J.get_job(job["id"])
    assert stored["last_status"] == "error"
    assert stored["last_delivery_queued"] is None
    assert "owner refused the turn" in stored["last_delivery_error"]
    assert executions.get_execution(execution_id)["delivery_outcome"] == "failed"
    assert len(calls) == 1
    _job_id, _execution_id, _error, kwargs = calls[0]
    assert kwargs.get("for_failure") is True
    assert kwargs.get("direct") is True
    assert kwargs.get("uncertain") is False


def test_an_ambiguous_receipt_is_reported_as_uncertain(tmp_path, monkeypatch):
    from cron import delivery_outcome

    calls = []
    monkeypatch.setattr(delivery_outcome, "record_delivery_result",
                        lambda job, execution_id, error, **kwargs: calls.append(kwargs))
    home = _home(tmp_path, monkeypatch)
    _job, _execution_id, _key = _queued_job(home, receipt_status="ambiguous",
                                            reason="owner died mid-turn")

    assert settle.settle_bot_chat_deliveries() == 1
    assert len(calls) == 1
    assert calls[0].get("uncertain") is True
    assert calls[0].get("for_failure") is False


def test_settling_while_the_run_is_still_in_flight_leaves_the_booking(tmp_path, monkeypatch):
    """The sweep must not clear a booking whose execution row is still running: the run's own
    ``mark_job_run``/``finish_execution`` would then leave the ledger at ``queued`` with nothing
    booking its receipt any more. Once the row turns terminal, the next tick settles it."""
    home = _home(tmp_path, monkeypatch)
    job = J.create_job(prompt=None, schedule="every 1h", name="standup-deck", script="fire.sh",
                       no_agent=True, deliver="bot-chat:(own)")
    execution = executions.create_execution(job["id"], source="builtin")
    key = settle._receipt_key(home.resolve(), job["id"], execution["id"], home.resolve())
    _write_receipt(home, key, "settled", reply="done")
    job.update(last_status="delivery_queued", last_run_at=J._hermes_now().isoformat(),
               last_delivery_queued={"bot-chat:(own)": {"status": "queued", "delivery_id": key}})
    J.save_jobs([job])

    assert settle.settle_bot_chat_deliveries() == 0
    stored = J.get_job(job["id"])
    assert stored["last_status"] == "delivery_queued"
    assert stored["last_delivery_queued"] == {
        "bot-chat:(own)": {"status": "queued", "delivery_id": key}}
    assert executions.get_execution(execution["id"])["delivery_outcome"] is None

    # The run finishes its own bookkeeping: terminal row, queued outcome (as mark_job_run's
    # caller writes it from the in-memory job).
    executions.finish_execution(execution["id"], success=True, delivery_outcome="queued")
    assert settle.settle_bot_chat_deliveries() == 1
    stored = J.get_job(job["id"])
    assert stored["last_status"] == "ok"
    assert stored["last_delivery_queued"] is None
    assert executions.get_execution(execution["id"])["delivery_outcome"] == "delivered"


def test_tick_housekeeping_runs_the_settlement(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(S, "_hermes_home", home)
    monkeypatch.setattr(S, "_sweep_mcp_orphans", lambda: None)
    monkeypatch.setattr(scheduler_authority, "reconcile_pending", lambda *, allow_connect=True: None)
    S._running_job_ids.clear()
    job, execution_id, _key = _queued_job(home, receipt_status="settled")

    assert S.tick(verbose=False) == 0  # idle tick: still settles the receipt
    assert J.get_job(job["id"])["last_status"] == "ok"
    assert J.get_job(job["id"])["last_delivery_queued"] is None
    assert executions.get_execution(execution_id)["delivery_outcome"] == "delivered"
