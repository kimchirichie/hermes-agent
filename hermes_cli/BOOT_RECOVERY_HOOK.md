# Boot recovery hook

`hermes_cli/boot_recovery.py` has a CLI (`hermes kanban boot-recovery --board all [--dry-run] [--json]`).

With `agent.restart_phased` on, `gateway/run_startup.py` calls `gateway.restart_resume.run_phased_boot_recovery`
after startup restore and BEFORE the kanban dispatcher opens. It runs the sweep once in a thread, refires cron
casualties (staggered, capped, once), and writes one self-check line to `logs/boot_recovery.log`. `run()` never
raises on a bad board and files its own card.

Local voice sessions are not touched by the stop or by boot recovery: no marker, no settle, no continuation.
