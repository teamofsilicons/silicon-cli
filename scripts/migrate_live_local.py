#!/usr/bin/env python3
"""One-time task-safe migration of registered Docker Silicons to host-local.

This is an operator script for retiring a legacy Docker fleet.  It deliberately
uses the same maintenance, checkpoint, health, and compensation hooks as the
transactional updater instead of stopping containers directly.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from silicon_cli import docker_runtime, interface_cli, registry, update
from silicon_cli.updater.generation import GenerationStore
from silicon_cli.updater.io import atomic_write_bytes, atomic_write_json
from silicon_cli.updater.journal import TERMINAL_STATES, TransactionJournal
from silicon_cli.updater.lock import InstanceLock


def _maintenance_status(install: registry.Install) -> dict:
    result = docker_runtime.run_active_python(
        install,
        ["-m", "core.maintenance", "--root", docker_runtime.CONTAINER_PATH, "status"],
    )
    lines = str(result.stdout or "").strip().splitlines()
    if result.returncode or not lines:
        return {"active_count": 1_000_000}
    try:
        value = json.loads(lines[-1])
    except json.JSONDecodeError:
        return {"active_count": 1_000_000}
    return value if isinstance(value, dict) else {"active_count": 1_000_000}


def _enable_fallback(path: Path) -> bool:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError("silicon.json is not an object")
    primary = "codex" if value.get("brain") == "codex" else "claude"
    fallback = "claude" if primary == "codex" else "codex"
    order = [
        item
        for item in value.get("brain_order", [])
        if item in {"claude", "codex"}
    ]
    if primary not in order:
        order.insert(0, primary)
    if fallback not in order:
        order.append(fallback)
    changed = value.get("brain_order") != order
    value["brain_order"] = order
    workers = value.get("workers") if isinstance(value.get("workers"), dict) else {}
    updated_workers = dict(workers)
    for kind in ("browser", "terminal", "writer"):
        providers = [
            item
            for item in workers.get(kind, [])
            if item in {"claude", "codex"}
        ]
        if primary not in providers:
            providers.insert(0, primary)
        if fallback not in providers:
            providers.append(fallback)
        changed = changed or workers.get(kind) != providers
        updated_workers[kind] = providers
    value["workers"] = updated_workers
    if changed:
        atomic_write_json(path, value, mode=0o600)
    return changed


def _restore_bytes(path: Path, before: bytes | None, mode: int) -> None:
    if before is None:
        if path.is_file() and not path.is_symlink():
            path.unlink()
        return
    atomic_write_bytes(path, before, mode=mode)


def migrate_one(name: str, deadline_seconds: float) -> dict:
    began = time.monotonic()
    install = registry.resolve_one(name)
    if not install.is_docker:
        return {"name": name, "result": "already-local", "elapsed_seconds": 0.0}

    root = Path(install.path).resolve()
    transaction_id = f"migrate-{int(time.time())}-{name}"
    target = "host-local"
    deadline = time.time() + deadline_seconds
    docker_hooks = update._docker_hooks(install)
    previous = docker_hooks.service_state()
    generation = GenerationStore(root).current()
    config_path = root / "silicon.json"
    cursor_path = root / "core" / "interface_state" / "interface_inbox_consumer.json"
    config_before = config_path.read_bytes()
    config_mode = stat.S_IMODE(config_path.stat().st_mode)
    cursor_before = (
        cursor_path.read_bytes()
        if cursor_path.is_file() and not cursor_path.is_symlink()
        else None
    )
    cursor_mode = (
        stat.S_IMODE(cursor_path.stat().st_mode) if cursor_before is not None else 0o600
    )
    delivery_quiesced = False
    stopped = False
    migrated = False

    try:
        with InstanceLock(root, transaction_id):
            active = [
                journal
                for journal in TransactionJournal.history(root)
                if journal.value.get("state") not in TERMINAL_STATES
            ]
            if active:
                raise RuntimeError(
                    f"unfinished update transaction: {active[0].transaction_id}"
                )
            docker_hooks.begin_maintenance(transaction_id, target)
            docker_hooks.request_drain(transaction_id, deadline)
            docker_hooks.await_quiescent(
                transaction_id,
                deadline,
                lambda: False,
                bool(previous.get("main")),
            )
            docker_hooks.quiesce_delivery()
            delivery_quiesced = True
            docker_hooks.set_phase(
                transaction_id, "checkpointing", "Securing migration checkpoint"
            )
            checkpoint = docker_hooks.create_checkpoint(
                transaction_id,
                str(generation.get("generation_id") or "legacy-flat"),
            )
            docker_hooks.verify_checkpoint(checkpoint)
            docker_hooks.set_phase(
                transaction_id, "updating", "Switching to host-local runtime"
            )
            docker_hooks.stop_services()
            stopped = True

        docker_runtime.migrate_local(name)
        migrated = True
        _enable_fallback(config_path)
        local_install = registry.resolve_one(name)
        local_hooks = update._local_hooks(local_install)
        local_hooks.reattach_maintenance(transaction_id, target, "updating")
        local_hooks.start_services(previous)
        stopped = False
        delivery_quiesced = False
        local_hooks.set_phase(
            transaction_id, "validating", "Checking host-local runtime"
        )
        if not local_hooks.health_check(previous):
            raise RuntimeError("host-local runtime failed health check")
        local_hooks.finish(transaction_id, "committed")
        # Stop the original Docker hook's Glass heartbeat. Its coordinator call
        # is expected to fail after the container is gone; the finally block in
        # MaintenanceProtocol still publishes the same committed terminal state.
        try:
            docker_hooks.finish(transaction_id, "committed")
        except Exception:
            pass
        return {
            "name": name,
            "result": "committed",
            "runtime": registry.resolve_one(name).runtime,
            "elapsed_seconds": round(time.monotonic() - began, 3),
            "service_state": local_hooks.service_state(),
        }
    except Exception as error:
        compensation_error = ""
        try:
            if migrated or registry.resolve_one(name).runtime == "local":
                try:
                    update._local_hooks(registry.resolve_one(name)).stop_services()
                except Exception:
                    pass
                GenerationStore(root).restore(generation)
                _restore_bytes(config_path, config_before, config_mode)
                _restore_bytes(cursor_path, cursor_before, cursor_mode)
                registry.update_install(
                    install.name,
                    runtime=install.runtime,
                    pid_file=install.pid_file,
                    service=install.service,
                    compose_file=install.compose_file,
                    image=install.image,
                    container_name=install.container_name,
                )
                docker_config = docker_runtime.load_config()
                if docker_config.get("enabled"):
                    docker_runtime.render_compose(docker_config)

            crossed_stop_boundary = stopped or not docker_runtime.container_running(install)
            if crossed_stop_boundary:
                docker_runtime.restore_one(
                    install,
                    container=bool(previous.get("container", True)),
                    main=bool(previous.get("main")),
                    glass_agent=bool(previous.get("glass_agent")),
                    interface=bool(previous.get("interface")),
                    reconcile=False,
                    allow_legacy_fence=False,
                )
                docker_hooks.set_phase(
                    transaction_id, "rolled_back", "Restoring Docker runtime"
                )
                if not docker_hooks.health_check(previous):
                    raise RuntimeError("Docker rollback failed health check")
                docker_hooks.finish(transaction_id, "rolled_back")
            else:
                if delivery_quiesced and previous.get("interface"):
                    docker_runtime.start_interface_daemon(install, required=True)
                try:
                    docker_hooks.cancel_drain(transaction_id)
                finally:
                    docker_hooks.finish(transaction_id, "failed")
        except Exception as compensation:
            compensation_error = str(compensation)
            traceback.print_exc()
        return {
            "name": name,
            "result": "failed",
            "error": str(error),
            "compensation_error": compensation_error,
            "elapsed_seconds": round(time.monotonic() - began, 3),
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--deadline", type=float, default=900.0)
    args = parser.parse_args()
    installs = [item for item in registry.installs() if item.is_docker]
    ranked = []
    for install in installs:
        status = _maintenance_status(install)
        ranked.append((int(status.get("active_count", 1_000_000)), install.name))
    names = [name for _active, name in sorted(ranked)]
    print(json.dumps({"event": "migration-start", "names": names}), flush=True)
    failures = 0
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futures = {
            pool.submit(migrate_one, name, args.deadline): name for name in names
        }
        for future in as_completed(futures):
            result = future.result()
            failures += result.get("result") == "failed"
            print(json.dumps(result, sort_keys=True), flush=True)
    print(
        json.dumps(
            {
                "event": "migration-complete",
                "failed": failures,
                "remaining_docker": sum(item.is_docker for item in registry.installs()),
            },
            sort_keys=True,
        ),
        flush=True,
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
