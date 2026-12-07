"""Review probe t_35b15e3a (C2): a cron job whose send LANDED, then got marked interrupted at the
stop, must not be refired — refiring it sends the same message twice.

Committed from ``profiles/reviewer/cache/scratch/c2probe/test_probe_c2_refire.py``; the assertions
are the reviewer's, unchanged.
"""
import time
from datetime import datetime, timedelta

from gateway import restart_resume as rr
from hermes_cli import boot_recovery as br


def test_landed_send_then_interrupt_mark_is_refired(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **k: root)
    from cron import jobs as cj

    monkeypatch.setattr(cj, "CRON_DIR", root / "cron")
    monkeypatch.setattr(cj, "JOBS_FILE", root / "cron" / "jobs.json")
    monkeypatch.setattr(cj, "OUTPUT_DIR", root / "cron" / "out")
    job = {"id": "rpt", "name": "rpt", "enabled": True, "state": "scheduled", "prompt": "x",
           "schedule": {"kind": "interval", "minutes": 600}, "deliver": "telegram:42",
           "next_run_at": (datetime.now().astimezone() + timedelta(hours=5)).isoformat(),
           "repeat": {"times": None, "completed": 0}, "fire_claim": None, "run_claim": None,
           "last_delivery_unverified": None, "last_delivery_error": None}
    cj.save_jobs([job])
    assert cj.mark_job_run(
        "rpt", False,
        "Gateway shutdown (restart) killed the job's tool subprocess before the run finished.")
    since = int(time.time()) - 3600
    cas = br.scan_cron(root, since, ordered=True)
    assert [c["job_id"] for c in cas] == ["rpt"]
    plan = rr.refire_cron_casualties(cas, root=root, ordered=True, since=since)
    assert plan["refire"] == [], (
        "a send that landed is refired: the delivery-evidence rule cannot see it")
