"""Review probe t_35b15e3a (C2): a later boot must not append a fresh ``boot-resume`` line under the
previous restart's id — §7.2's settlement would then see a false "fresh line with this restart_id".

Committed from ``profiles/reviewer/cache/scratch/c2probe/test_probe_c2_journal.py``; the assertions
are the reviewer's, unchanged.
"""
import json

from gateway import restart_journal as j
from gateway import restart_resume as rr


def test_crash_boot_reuses_old_restart_id(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    j.write("request", "OLD-ID")
    j.write("force", "OLD-ID")
    # restart completed, its boot wrote boot-resume
    rr._journal_boot_resume({"cards": {}}, 0, {"skipped": {}})
    # later: a crash (no request line), then a boot
    rr._journal_boot_resume({"cards": {}}, 0, {"skipped": {}})
    lines = [json.loads(line) for line in j.journal_path().read_text().splitlines()]
    boots = [line for line in lines if line["kind"] == "boot-resume"]
    assert len(boots) == 1, (
        f"crash boot wrote a fresh boot-resume against the stale id: {len(boots)} lines")
