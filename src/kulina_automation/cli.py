from __future__ import annotations

import argparse
import json
import logging
import sys

from .config import Config
from .audit import configure_audit_log
from .doctor import run_doctor
from .store import Store
from .workflow import WorkerLock, Workflow


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="kulina")
    subparsers = result.add_subparsers(dest="command", required=True)
    subparsers.add_parser("doctor")
    subparsers.add_parser("status")
    collect = subparsers.add_parser("collect")
    collect.add_argument("--dry-run", action="store_true", required=True)
    worker = subparsers.add_parser("worker")
    worker_mode = worker.add_mutually_exclusive_group(required=True)
    worker_mode.add_argument("--once", action="store_true")
    worker_mode.add_argument("--daemon", action="store_true")
    return result


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    config = Config.load()
    config.ensure_runtime_dirs()
    configure_audit_log(config.audit_log_file)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if arguments.command == "doctor":
        result = run_doctor(config)
        print(json.dumps(result, indent=2))
        return 0 if result["overall_healthy"] else 1
    store = Store(config.state_db)
    try:
        if arguments.command == "status":
            current = store.current()
            pending_action = store.current_pending_action()
            print(
                json.dumps(
                    {
                        "status": current["status"] if current else "idle",
                        "run_id": current["run_id"] if current else None,
                        "expires_at": current["expires_at"] if current else None,
                        "pending_action": (
                            {
                                "action_id": pending_action["action_id"],
                                "action_type": pending_action["action_type"],
                                "status": pending_action["status"],
                                "expires_at": pending_action["expires_at"],
                            }
                            if pending_action
                            else None
                        ),
                        "runtime": store.runtime_health(),
                        "live_ordering_enabled": config.live_ordering_enabled,
                        "live_cancellation_enabled": (
                            config.live_cancellation_enabled
                        ),
                        "live_replacement_enabled": (
                            config.live_replacement_enabled
                        ),
                        "restore_previous_app_after_reads": (
                            config.restore_previous_app_after_reads
                        ),
                    },
                    indent=2,
                )
            )
            return 0
        with WorkerLock(config.lock_file):
            workflow = Workflow(config, store)
            if arguments.command == "collect":
                proposal = workflow.collect(send=False)
                print(
                    json.dumps(
                        proposal.to_dict() if proposal else {"status": "already_scheduled"},
                        indent=2,
                    )
                )
            elif arguments.command == "worker":
                if arguments.daemon:
                    workflow.run_daemon()
                else:
                    workflow.scheduled_tick()
                    print(json.dumps({"status": "ok"}))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
