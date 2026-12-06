"""Retire a proven obsolete external CPU reservation without replacing measured capacity."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import uuid

from node_registration import (Config, Runner, identity_sql, json_literal, literal,
                               positive_int, require, utc_now, validate_capacity_document,
                               validate_database, write_private)


FILES = (
    'before.json', 'after.json', 'installation-complete.json', 'activation-complete.json',
    'reservation-retirement.json', 'rebind-intent.json', 'rebind-complete.json',
    'rebind-prior/policy', 'rebind-candidate/policy', 'rebind-candidate/authority', 'rebind-candidate/approval',
)
ASSETS = {'policy', 'program', 'hook', 'approval', 'authority', 'manifest'}
CPU_TOTALS = {'reserved_cpu_threads', 'allocation_ratio', 'committed_vcpu', 'allocatable_vcpu'}
STAMP = 'pickle-node-cpu-reservation-before-v1'


def canonical(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def pin(value):
    require(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value), 'An exact SHA-256 pin is required')
    return value


def protected_dir(path):
    info = path.lstat()
    require(path.is_absolute() and stat.S_ISDIR(info.st_mode) and info.st_uid == 0
            and stat.S_IMODE(info.st_mode) == 0o700, 'Use an absolute root-only protected directory')


def protected_bytes(path):
    require(path.is_absolute(), 'Protected evidence path must be absolute')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600, 'Expected a root-owned regular 0600 file')
        raw = f.read(4 * 1024 * 1024 + 1)
        require(0 < len(raw) <= 4 * 1024 * 1024, 'Protected evidence exceeds its expected size')
    return raw


def decode(raw):
    def distinct(rows):
        value = {}
        for key, item in rows:
            require(key not in value, 'Repeated evidence field')
            value[key] = item
        return value
    result = json.loads(raw, object_pairs_hook=distinct)
    require(type(result) is dict, 'Expected a JSON evidence object')
    return result


def config_from(path):
    return Config.from_dict(decode(protected_bytes(path)))


def evidence_files(directory):
    protected_dir(directory)
    for subdir in ('rebind-prior', 'rebind-candidate'):
        protected_dir(directory / subdir)
    raw = {name: protected_bytes(directory / name) for name in FILES}
    return raw, digest(canonical({name: digest(value) for name, value in raw.items()}))


def fresh(value, now):
    seen = datetime.fromisoformat(value)
    require(seen.tzinfo is not None and 0 <= (now - seen).total_seconds() <= 900,
            'CPU reservation evidence must be fresh within 15 minutes')
    return seen


def node_vms_sql(node_id):
    return f"""(SELECT coalesce(jsonb_agg(jsonb_build_object('vmid',v.proxmox_vmid,
             'vcpu',v.vcpu,'status',v.status) ORDER BY v.proxmox_vmid), '[]'::jsonb)
      FROM public.vms v WHERE v.node_id={node_id} AND v.deleted_at IS NULL AND v.status <> 'DELETED')"""


def busy_sql(node_id):
    live = f"v.node_id={node_id} AND v.deleted_at IS NULL AND v.status <> 'DELETED'"
    return f"""EXISTS (SELECT 1 FROM public.vms v WHERE {live} AND
        (v.pending_power_action IS NOT NULL OR v.power_operation_id IS NOT NULL OR v.delete_kind IS NOT NULL
         OR v.status IN ('CREATING','REBOOTING','DELETING')))
     OR EXISTS (SELECT 1 FROM public.provisioning_tasks t JOIN public.vms v ON v.id=t.vm_id
                 WHERE {live} AND t.status NOT IN ('DONE','FAILED'))
     OR EXISTS (SELECT 1 FROM public.vm_power_dispatches d JOIN public.vms v ON v.id=d.vm_id
                 WHERE {live} AND NOT d.terminal)
     OR EXISTS (SELECT 1 FROM public.vm_network_path_operations o JOIN public.vms v ON v.id=o.vm_id
                 WHERE {live} AND o.phase <> 'DONE')
     OR EXISTS (SELECT 1 FROM public.gpu_operations o JOIN public.gpu_allocations a ON a.id=o.allocation_id
                JOIN public.vms v ON v.id=a.vm_id WHERE {live} AND o.phase IN ('PENDING','RUNNING'))"""


def snapshot_sql(config):
    return f"""BEGIN READ ONLY;
SET LOCAL statement_timeout = '20s';
SET LOCAL search_path = pg_catalog, public;
DO $cpu_handoff_snapshot$
DECLARE open_claims bigint := 0;
BEGIN
    IF to_regclass('public.vm_node_handoffs') IS NOT NULL THEN
        EXECUTE 'SELECT count(*) FROM public.vm_node_handoffs WHERE closed_at IS NULL' INTO open_claims;
    END IF;
    PERFORM set_config('pickle.cpu_registration_open_claims', open_claims::text, true);
END
$cpu_handoff_snapshot$;
SELECT jsonb_build_object('identity', {identity_sql()}, 'node', to_jsonb(n),
    'managed', {node_vms_sql('n.id')}, 'busy', ({busy_sql('n.id')}),
    'open_handoffs', current_setting('pickle.cpu_registration_open_claims')::bigint)
FROM public.nodes n WHERE n.name = {literal(config.node)};
COMMIT;
"""


def validate_before(config, snapshot):
    validate_database(config, snapshot['identity'])
    node = snapshot['node']
    require(node['name'] == config.node and config.existing_public_id is not None
            and node['public_id'] == config.existing_public_id and node['status'] == 'MAINTENANCE',
            'Existing node UUID and an explicit MAINTENANCE state are required')
    require((node['api_host'], node['vm_bridge'], node['storage']) == (config.api_url, config.bridge, config.storage)
            and node['labels']['node_registration']['cluster'] == config.cluster, 'Existing node identity differs')
    require(snapshot['busy'] is False and snapshot['open_handoffs'] == 0, 'Node work or a VM handoff remains open')
    entries = snapshot['managed']
    ids = [positive_int(row['vmid'], 'managed VMID') for row in entries]
    require(ids == sorted(set(ids)) and all(vmid >= 100 for vmid in ids), 'Unresolved or duplicate managed QEMU ID')
    require(all(row['status'] in {'RUNNING', 'STOPPED'} for row in entries),
            'Only settled managed VM states may enter CPU retirement')
    cap = node['labels']['placement_capacity']
    validate_capacity_document(cap)
    require(cap['schema_version'] == 2 and config.committed_vcpu == 0
            and cap['cpu_policy']['committed_vcpu'] > 0
            and config.cpu_allocation_ratio == cap['cpu_policy']['allocation_ratio']
            and config.reserve_cpu_threads == cap['reserved']['cpu_threads']
            and node['cpu_threads'] == cap['physical']['cpu_threads'], 'Existing CPU reservation is not eligible for retirement')
    require(sum(positive_int(row['vcpu'], 'allocated vCPU') for row in entries) <= cap['allocatable']['cpu_threads'],
            'Existing registered VM allocation already exceeds its reviewed CPU budget')
    return ids, cap


def check_host(config):
    require(os.geteuid() == 0 and socket.gethostname().split('.')[0] == config.database_hostname,
            'Run as root on the exact expected PostgreSQL host')


def collect_before(config, runner, now=None):
    check_host(config)
    snapshot = runner.postgres(config, snapshot_sql(config))
    ids, _ = validate_before(config, snapshot)
    return {'format': STAMP, 'observed_at_utc': (now or utc_now()).isoformat(),
            'managed_qemu_vmids': ids, 'snapshot': snapshot}


def guest_ids(observation):
    return sorted(guest['vmid'] for guest in observation['guests']
                  if guest['kind'] == 'qemu' and guest['template'] is False)


def prove(config, before_raw, native_raw, now=None):
    now = now or utc_now()
    before = decode(before_raw)
    require(before['format'] == STAMP, 'Wrong CPU reservation snapshot format')
    db_at = fresh(before['observed_at_utc'], now)
    ids, cap = validate_before(config, before['snapshot'])
    require(before['managed_qemu_vmids'] == ids, 'Database managed IDs do not match the snapshot')
    evidence = {name: decode(raw) for name, raw in native_raw.items()}
    old, new = evidence['before.json'], evidence['after.json']
    retired, intent, complete = (evidence[name] for name in (
        'reservation-retirement.json', 'rebind-intent.json', 'rebind-complete.json'))
    policy_before, policy_after = evidence['rebind-prior/policy'], evidence['rebind-candidate/policy']
    reviewed = digest(native_raw['reservation-retirement.json'])
    boot = old['boot_id']
    require(str(uuid.UUID(boot)) == boot and all(item['node'] == config.node and item['boot_id'] == boot
            for item in (old, new, retired, intent, complete)), 'Native proofs do not describe the same node and boot')
    require(db_at <= fresh(retired['observed_at_utc'], now) <= fresh(new['observed_at_utc'], now)
            and fresh(old['observed_at_utc'], now) <= fresh(new['observed_at_utc'], now),
            'Native rebind and database evidence chronology differs')
    require(type(retired['schema_version']) is int and retired['schema_version'] == 1
            and retired['db_inventory_sha256'] == digest(before_raw)
            and retired['managed_qemu_vmids'] == ids
            and complete['reservation_retirement_sha256'] == intent['reservation_retirement_sha256'] == reviewed,
            'The completed rebind must bind the reviewed database inventory and retirement evidence')
    entries = retired['retired']
    retired_ids = [positive_int(row['vmid'], 'retired VMID') for row in entries]
    committed = cap['cpu_policy']['committed_vcpu']
    require(retired_ids and len(retired_ids) == len(set(retired_ids)) and not set(retired_ids).intersection(ids)
            and sum(positive_int(row['vcpu'], 'retired vCPU') for row in entries) == committed,
            'Archived external guests do not exactly cover the prior commitment')
    for row in entries:
        pin(row['evidence_sha256'])
    require(old['guests'] == new['guests'] and guest_ids(old) == ids and old['topology'] == new['topology'],
            'Native managed guests or CPU topology changed during retirement')
    require(len(old['topology']) == cap['physical']['cpu_threads'] and old['kernel'] == new['kernel']
            == complete['actual_running_kernel'] and intent['unchanged_runtime_masks'] is True
            and complete['runtime_masks_verified'] is True, 'Native runtime and physical CPU count do not match')
    old_masks = old['masks']
    expected = {**old_masks, 'committed_vcpu': 0, 'allocatable_vcpu': cap['allocatable']['cpu_threads'] + committed}
    require(CPU_TOTALS <= set(old_masks) and old_masks['reserved_cpu_threads'] == cap['reserved']['cpu_threads']
            and old_masks['allocation_ratio'] == cap['cpu_policy']['allocation_ratio']
            and old_masks['committed_vcpu'] == committed and old_masks['allocatable_vcpu'] == cap['allocatable']['cpu_threads']
            and new['masks'] == expected and complete['allocatable_vcpu'] == expected['allocatable_vcpu'],
            'Native CPU masks or capacity math do not match the approved retirement')
    require(policy_before['node'] == config.node and policy_before['committed_vcpu'] == committed
            and policy_after == {**policy_before, 'committed_vcpu': 0}, 'CPU policy changes outside the retirement are forbidden')
    require(set(intent['old']) == set(intent['new']) == ASSETS and complete['candidate'] == intent['new']
            and intent['old']['policy'] == digest(native_raw['rebind-prior/policy'])
            and intent['new']['policy'] == digest(native_raw['rebind-candidate/policy'])
            and all(intent['old'][key] == intent['new'][key] for key in ('program', 'hook')),
            'Installed runtime and policy bundle proof differs')
    for key in ASSETS:
        pin(intent['old'][key])
        pin(intent['new'][key])
    authority = evidence['rebind-candidate/authority']
    approval = evidence['rebind-candidate/approval']
    require(digest(native_raw['rebind-candidate/authority']) == intent['new']['authority']
            and digest(native_raw['rebind-candidate/approval']) == intent['new']['approval']
            and authority == {'schema_version': 1, 'operation': 'installed-cpu-isolation-rebind',
                              'node': config.node, 'before': intent['old'],
                              'candidate': {key: intent['new'][key] for key in ('program', 'policy')},
                              'reservation_retirement_sha256': reviewed},
            'Protected native authority differs from the retirement and installed bundle')
    require(approval['node'] == config.node and approval['authority_sha256'] == intent['new']['authority']
            and approval['policy_sha256'] == intent['new']['policy']
            and approval['program_sha256'] == intent['new']['program']
            and approval['persistent_boot_reapply'] is True
            and isinstance(approval['user_approval_ref'], str) and bool(approval['user_approval_ref'].strip()),
            'Protected native approval does not cover the reviewed candidate')
    pin(approval['user_approval_sha256'])
    starts = datetime.fromisoformat(approval['window_start_utc'])
    ends = datetime.fromisoformat(approval['window_end_utc'])
    require(starts.tzinfo is not None and ends.tzinfo is not None
            and 0 < (ends - starts).total_seconds() <= 7200, 'Invalid approved native rebind window')
    for name in ('installation-complete.json', 'activation-complete.json'):
        proof = evidence[name]
        require(proof['producer'] == 'pve-cpu-isolation-native-v1' and proof['node'] == config.node
                and proof['boot_id'] == boot and proof['policy_sha256'] == intent['new']['policy']
                and proof['authority_sha256'] == intent['new']['authority'] and proof['program_sha256'] == intent['new']['program']
                and proof['masks'] == expected and proof['userland_masks_equal'] is True
                and proof['known_qemu_and_templates_enrolled'] is True and proof['host_or_guest_changed'] is False
                and starts <= fresh(proof['observed_at_utc'], now) < ends
                and fresh(proof['observed_at_utc'], now) >= fresh(new['observed_at_utc'], now),
                'Native installation or activation attestation differs')
    require(evidence['installation-complete.json']['observation_sha256'] == digest(native_raw['after.json']),
            'Completed installation does not bind the exact after observation')
    desired = deepcopy(before['snapshot']['node'])
    changed = desired['labels']['placement_capacity']
    changed['cpu_policy']['committed_vcpu'] = 0
    changed['allocatable']['cpu_threads'] = expected['allocatable_vcpu']
    validate_capacity_document(changed)
    return before['snapshot'], desired


def apply_sql(config, snapshot, desired):
    return f"""BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '25s';
SET LOCAL search_path = pg_catalog, public;
DO $retire_cpu$
DECLARE n public.nodes%ROWTYPE; open_claims bigint := 0;
BEGIN
    IF {identity_sql()} IS DISTINCT FROM {json_literal(snapshot['identity'])} THEN
        RAISE EXCEPTION 'PostgreSQL identity changed';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('node-registration:' || {literal(config.node)}, 0));
    SELECT * INTO n FROM public.nodes WHERE name = {literal(config.node)} FOR UPDATE;
    IF n.public_id IS DISTINCT FROM {literal(config.existing_public_id)}::uuid OR n.status <> 'MAINTENANCE'
       OR to_jsonb(n) IS DISTINCT FROM {json_literal(snapshot['node'])} THEN
        RAISE EXCEPTION 'Reviewed node or maintenance ownership changed';
    END IF;
    PERFORM id FROM public.vms WHERE node_id=n.id AND deleted_at IS NULL AND status <> 'DELETED'
      ORDER BY id FOR UPDATE;
    IF to_regclass('public.vm_node_handoffs') IS NOT NULL THEN
        EXECUTE 'SELECT count(*) FROM public.vm_node_handoffs WHERE closed_at IS NULL' INTO open_claims;
    END IF;
    IF open_claims <> 0 OR ({busy_sql('n.id')})
       OR {node_vms_sql('n.id')} IS DISTINCT FROM {json_literal(snapshot['managed'])} THEN
        RAISE EXCEPTION 'Reviewed managed guests or operation inventory changed';
    END IF;
    UPDATE public.nodes
       SET labels = jsonb_set(jsonb_set(n.labels, '{{placement_capacity,cpu_policy,committed_vcpu}}', '0', false),
           '{{placement_capacity,allocatable,cpu_threads}}',
           to_jsonb({desired['labels']['placement_capacity']['allocatable']['cpu_threads']}::bigint), false)
     WHERE id = n.id RETURNING * INTO n;
    IF to_jsonb(n) IS DISTINCT FROM {json_literal(desired)} THEN
        RAISE EXCEPTION 'CPU retirement would preserve neither the reviewed row nor scope';
    END IF;
END
$retire_cpu$;
SELECT to_jsonb(n) FROM public.nodes n WHERE name = {literal(config.node)};
COMMIT;
"""


def durable_record(path, value):
    write_private(path, value)
    with path.open('rb') as saved:
        os.fsync(saved.fileno())
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def retire(config, before_path, before_sha, native_dir, native_sha, runner, *, apply=False, backup_dir=None):
    check_host(config)
    before_raw = protected_bytes(before_path)
    require(digest(before_raw) == pin(before_sha), 'Database before-row checksum differs from review')
    raw, evidence_sha = evidence_files(native_dir)
    require(evidence_sha == pin(native_sha), 'Native evidence bundle differs from review')
    expected, desired = prove(config, before_raw, raw)
    require(runner.postgres(config, snapshot_sql(config)) == expected, 'Current database differs from the reviewed before-row')
    summary = {'mode': 'apply' if apply else 'dry-run', 'node': desired['name'], 'public_id': desired['public_id'],
               'before_sha256': before_sha, 'native_sha256': native_sha,
               'placement_capacity': desired['labels']['placement_capacity']}
    if not apply:
        return summary
    require(backup_dir is not None, 'Apply requires a protected backup directory')
    protected_dir(backup_dir)
    operation = uuid.uuid4().hex
    durable_record(backup_dir / f'{operation}-before.json', {'review': summary, 'before': expected, 'requested': desired})
    applied = runner.postgres(config, apply_sql(config, expected, desired))
    require(applied == desired, 'The written row differs; inspect the protected before record before retrying')
    durable_record(backup_dir / f'{operation}-commit.json', {'review': summary, 'after': applied})
    after = runner.postgres(config, snapshot_sql(config))
    require(after == {**expected, 'node': desired}, 'Independent database readback differs after application')
    durable_record(backup_dir / f'{operation}-after.json', {'review': summary, 'after': after})
    return {**summary, 'operation_id': operation}
