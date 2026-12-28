#!/usr/bin/env python3
"""Keep Proxmox guest power policy and verify the serial startup result."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


START_COMMAND = (
    "/usr/bin/pvesh", "--nooutput", "create", "/nodes/localhost/startall",
    "--max-workers", "1",
)
START_LINE = re.compile(r"Starting (VM|CT) ([0-9]+)( failed:.*)?")
START_NOTE = re.compile(r"Waiting for [0-9]+ seconds \(startup delay\)|"
                        r"removed left over backup lock from '[0-9]+'!")
RESULT = Path("/run/pickle-pve-guest-start/result.json")
GUEST_UNIT_PROPERTIES = ("LoadState", "ActiveState", "ExecMainStartTimestampMonotonic")
RETRY_START = "start"
RETRY_WAIT = "wait"
RETRY_SKIP = "skip"
RETRY_BLOCKED = "blocked"
# A skip the caller records for the rest of the boot: guests were started by hand.
RETRY_HANDOVER = "handover"


def parse_unit_properties(text):
    """Read `systemctl show -p` output, refusing a missing or repeated property."""
    values = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key in values:
            raise ValueError(f"unexpected systemctl show line: {line!r}")
        values[key] = value
    if set(values) != set(GUEST_UNIT_PROPERTIES):
        raise ValueError("systemctl show did not return the requested properties")
    return values


def retry_decision(boot_id, state, guest_unit, network_active, running_guests):
    """Decide whether the timer may run start-guests for a start pve-guests skipped.

    `guest_unit` holds `GUEST_UNIT_PROPERTIES` of pve-guests.service and
    `running_guests` is called only when every other condition allows a start,
    so the guest inventory is read last. Returns `(action, reason)`. Only
    RETRY_START lets the caller start guests, and RETRY_BLOCKED must leave a
    failed unit: it covers every state that needs an operator. RETRY_HANDOVER
    asks the caller to record that the operator owns guest start for this boot,
    so guests the operator stops later are never started by the timer.
    """
    if guest_unit["LoadState"] != "loaded":
        return RETRY_BLOCKED, "pve-guests.service is not loaded"
    if guest_unit["ExecMainStartTimestampMonotonic"] != "0":
        return RETRY_SKIP, "pve-guests ran its start during this boot"
    if guest_unit["ActiveState"] == "activating":
        return RETRY_WAIT, "pve-guests is starting"
    if guest_unit["ActiveState"] != "inactive":
        return RETRY_BLOCKED, f"pve-guests is {guest_unit['ActiveState']} without having run its start"
    if state is None:
        return RETRY_BLOCKED, "production-network state is missing"
    if state.get("phase") != "active" or state.get("pending") is not False:
        return RETRY_BLOCKED, "production network is not committed and active"
    recovery = state.get("guest_start_recovery")
    if recovery and recovery.get("status") == "COMPLETED" and recovery.get("boot_id") == boot_id:
        return RETRY_SKIP, "guest start recovery already completed during this boot"
    automatic = state.get("guest_start_auto")
    if not (automatic and automatic.get("boot_id") == boot_id):
        automatic = None
    if automatic and automatic.get("status") != "HANDED_OVER":
        return RETRY_BLOCKED, "automatic guest start already failed during this boot"
    if recovery:
        if not recovery.get("boot_id"):
            return RETRY_BLOCKED, "legacy guest start recovery record needs operator investigation"
        if recovery.get("status") in ("STARTING", "UNKNOWN"):
            return RETRY_BLOCKED, f"guest start recovery is {recovery['status']} and needs operator investigation"
        if recovery.get("status") != "COMPLETED":
            return RETRY_BLOCKED, "unknown guest start recovery status"
    if automatic:
        return RETRY_SKIP, "the operator took over guest start during this boot"
    if not network_active:
        return RETRY_WAIT, "the production network unit is not active"
    running = running_guests()
    if running:
        return RETRY_HANDOVER, f"guests {running} are already running; leaving this boot to the operator"
    return RETRY_START, "pve-guests skipped its start and every precondition holds"


def stopped_guests(result, run):
    """Use the native started roster and check for failures hidden by startall."""
    started = {"VM": set(), "CT": set()}
    failures = set()
    for line in (result.stdout + "\n" + result.stderr).splitlines():
        line = line.strip()
        if line in ('', 'waiting for quorum ...', 'got quorum', 'TASK OK') or START_NOTE.fullmatch(line):
            continue
        match = START_LINE.fullmatch(line)
        if match is None:
            raise RuntimeError('unexpected Proxmox startup output; inspect the native task log')
        kind, vmid_text, error = match.groups()
        vmid = int(vmid_text)
        started[kind].add(vmid)
        if error:
            failures.add(vmid)
    for kind, api in (("VM", "qemu"), ("CT", "lxc")):
        if started[kind]:
            current = run(["/usr/bin/pvesh", "get", f"/nodes/localhost/{api}",
                           "--output-format", "json"])
            rows = json.loads(current.stdout)
            running = {row["vmid"] for row in rows if row["status"] == "running"}
            failures.update(started[kind] - running)
    return sorted(failures)


def run_cli(argv, **kwargs):
    return subprocess.run(argv, check=True, capture_output=True, text=True,
                          timeout=40, **kwargs)


def boot():
    # The readiness unit runs after pve-guests. If this script is interrupted,
    # a missing result fails readiness. Keep the native stopall lifecycle
    # available when a guest or startup verification has failed.
    RESULT.unlink(missing_ok=True)
    report = {"command_ok": False, "failed_vmids": [], "verified": False}
    try:
        result = subprocess.run(START_COMMAND, capture_output=True, text=True)
        print(result.stdout, end="", flush=True)
        print(result.stderr, end="", file=sys.stderr, flush=True)
        report["command_ok"] = result.returncode == 0
        if report["command_ok"]:
            report["failed_vmids"] = stopped_guests(result, run_cli)
            report["verified"] = True
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Proxmox guest startup verification error: {type(error).__name__}",
              file=sys.stderr)
    RESULT.write_text(json.dumps(report) + "\n", encoding="utf-8")


def check():
    report = json.loads(RESULT.read_text(encoding="utf-8"))
    print(json.dumps(report))
    return 0 if report["command_ok"] and report["verified"] and not report["failed_vmids"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("boot", "check"))
    if parser.parse_args().mode == "boot":
        boot()
    else:
        raise SystemExit(check())
