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
