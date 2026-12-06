#!/usr/bin/env python3
"""Collect one PVE node or preview/apply its registration in an isolated database."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / 'lib'))
from node_registration import Config, RegistrationError, Runner, collect, register, require, write_private
from node_cpu_registration import collect_before, config_from, durable_record, evidence_files, protected_dir, retire


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='mode', required=True)
    collector = commands.add_parser('collect', help='Read-only measurements on the expected PVE node')
    collector.add_argument('--config', type=Path, required=True)
    collector.add_argument('--output', type=Path, required=True)
    registration = commands.add_parser('register', help='Read-only preview unless --apply is present')
    registration.add_argument('--inventory', type=Path, required=True)
    registration.add_argument('--inventory-sha256', required=True)
    registration.add_argument('--apply', action='store_true')
    registration.add_argument('--backup-dir', type=Path)
    cpu_before = commands.add_parser('collect-cpu-reservation', help='Read-only snapshot on the expected database host')
    cpu_before.add_argument('--config', type=Path, required=True)
    cpu_before.add_argument('--output', type=Path, required=True)
    cpu_evidence = commands.add_parser('cpu-reservation-evidence', help='Calculate the protected native evidence digest')
    cpu_evidence.add_argument('--native-dir', type=Path, required=True)
    cpu_retire = commands.add_parser('retire-cpu-reservation', help='Preview or apply only the proven CPU retirement')
    cpu_retire.add_argument('--config', type=Path, required=True)
    cpu_retire.add_argument('--before', type=Path, required=True)
    cpu_retire.add_argument('--before-sha256', required=True)
    cpu_retire.add_argument('--native-dir', type=Path, required=True)
    cpu_retire.add_argument('--native-sha256', required=True)
    cpu_retire.add_argument('--backup-dir', type=Path)
    cpu_retire.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    runner = Runner()
    if args.mode == 'collect':
        config = Config.from_dict(json.loads(args.config.read_text()))
        report = collect(config, runner)
        write_private(args.output, report)
        print(json.dumps({'inventory': str(args.output), 'sha256': hashlib.sha256(args.output.read_bytes()).hexdigest(),
                          'node': config.node, 'mode': 'read-only collection'}, indent=2))
    elif args.mode == 'register':
        raw = args.inventory.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        require(digest == args.inventory_sha256, 'Inventory checksum differs from the reviewed input')
        print(json.dumps(register(json.loads(raw), digest, runner, apply=args.apply, backup_dir=args.backup_dir), indent=2))
    elif args.mode == 'collect-cpu-reservation':
        protected_dir(args.output.parent)
        before = collect_before(config_from(args.config), runner)
        durable_record(args.output, before)
        print(json.dumps({'before': str(args.output), 'sha256': hashlib.sha256(args.output.read_bytes()).hexdigest(),
                          'managed_qemu_vmids': before['managed_qemu_vmids']}, indent=2))
    elif args.mode == 'cpu-reservation-evidence':
        _, evidence_sha = evidence_files(args.native_dir)
        print(json.dumps({'native_dir': str(args.native_dir), 'sha256': evidence_sha}, indent=2))
    else:
        print(json.dumps(retire(config_from(args.config), args.before, args.before_sha256,
                                args.native_dir, args.native_sha256, runner,
                                apply=args.apply, backup_dir=args.backup_dir), indent=2))


if __name__ == '__main__':
    try:
        main()
    except (RegistrationError, ValueError, KeyError, OSError) as error:
        print(f'node registration: {error}', file=sys.stderr)
        sys.exit(1)
