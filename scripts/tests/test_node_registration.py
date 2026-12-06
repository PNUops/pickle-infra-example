#!/usr/bin/env python3
"""Node collection, reservation and narrowly scoped database-write tests."""
from dataclasses import asdict, replace
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/lib'))
from node_registration import Config, RegistrationError, Runner, apply_sql, capacity, collect, config_document, preview, register, snapshot_sql, utc_now, validate_capacity_document, validate_report
import node_cpu_registration as retirement

CONFIG = Config.from_dict(json.loads((ROOT / 'examples/node-registration.json').read_text()))
PUBLIC_ID = 'ea9b79b8-cb30-4ee0-b3c2-b05a1a65b8c0'


def report(config=CONFIG):
    measured_at = utc_now().isoformat()
    return {'schema_version': 1, 'config': asdict(config), 'measured_at': measured_at,
            'boot_id': 'f49b7688-df8c-4854-9e8f-7916b6f51920',
            'placement_capacity': capacity({'cpu_threads': 32, 'memory_mb': 65536, 'disk_gb': 1024}, config, measured_at),
            'thin_pool': {'vg': 'pve', 'pool': 'data', 'total_bytes': 1024**4, 'available_bytes': 900 * 1024**3},
            'checks': {'cluster': True, 'local_api_address': True, 'bridge': True, 'thin_pool': True,
                       'ca_hostname_https': True, 'local_gateway_required': False}, 'ca_sha256': 'a' * 64}


def snapshot(config=CONFIG, *, existing=False):
    pool = {'id': 7, 'name': config.pool_name, 'cidr': config.pool_cidr, 'gateway': config.pool_gateway}
    node = {'id': 3, 'public_id': PUBLIC_ID, 'name': config.node, 'api_host': config.api_url,
            'status': 'MAINTENANCE', 'cpu_threads': 32, 'memory_mb': 57344, 'disk_capacity_gb': 1024,
            'vm_bridge': config.bridge, 'storage': config.storage, 'ip_pool_id': pool['id'],
            'labels': {'gpu': config.gpu_node, 'operator-label': 'keep'}} if existing else None
    return {'identity': {'database': config.database, 'user': 'postgres', 'local_socket': True,
                         'primary': True, 'system_identifier': config.database_system_identifier},
            'pool': pool, 'node': node, 'allocated_memory_mb': 0, 'allocated_vcpu': 0, 'allocated_disk_gb': 0}


class CollectionRunner(Runner):
    def api(self, path, *arguments):
        if path == '/cluster/status':
            return [{'type': 'cluster', 'name': CONFIG.cluster, 'quorate': 1},
                    {'type': 'node', 'name': CONFIG.node, 'online': 1}]
        if path.endswith('/status') and '/storage/' not in path:
            return {'cpuinfo': {'cpus': 32}, 'memory': {'total': 65536 * 1024**2}}
        if path.startswith('/storage/'):
            return {'type': 'lvmthin', 'vgname': 'pve', 'thinpool': 'data'}
        return {'active': 1, 'enabled': 1, 'total': 1024**4, 'avail': 900 * 1024**3}

    def run(self, command, **kwargs):
        if command[:3] == ['ip', '-j', '-d']:
            return json.dumps([{'ifname': CONFIG.bridge, 'flags': ['UP'], 'mtu': 1370,
                                'linkinfo': {'info_kind': 'bridge'}}])
        if command[:3] == ['ip', '-j', '-4']:
            return json.dumps([{'ifname': 'uplink', 'addr_info': [{'local': CONFIG.api_address}]}])
        if command[0] == 'lvs':
            return json.dumps({'report': [{'lv': [{'vg_name': 'pve', 'lv_name': 'data', 'lv_size': str(1024**4),
                                                  'segtype': 'thin-pool', 'lv_active': 'active'}]}]})
        if command[0] == 'curl':
            assert '--cacert' in command and '--resolve' in command and '-k' not in command
            return '200'
        return 'f49b7688-df8c-4854-9e8f-7916b6f51920'


class NodeRegistrationTests(unittest.TestCase):
    def test_standby_collection_does_not_require_local_gateway_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / 'public-ca.pem'
            ca.write_text('public certificate fixture')
            config = replace(CONFIG, ca_file=str(ca))
            with patch('node_registration.os.geteuid', return_value=0), \
                 patch('node_registration.socket.gethostname', return_value=CONFIG.node):
                result = collect(config, CollectionRunner())
        self.assertFalse(result['checks']['local_gateway_required'])
        self.assertEqual(result['placement_capacity']['allocatable'], {'cpu_threads': 28, 'memory_mb': 57344, 'disk_gb': 896})

    def test_configuration_requires_explicit_reserves_and_database_identity(self):
        for missing in ('reserve_cpu_threads', 'reserve_memory_mb', 'reserve_disk_gb', 'gpu_node', 'database_system_identifier'):
            config = asdict(CONFIG)
            del config[missing]
            with self.assertRaises(RegistrationError):
                Config.from_dict(config)
        for change in ({'node': "bad';drop"}, {'api_url': 'https://user:password@node.example:8006'},
                       {'reserve_memory_mb': True}, {'pool_cidr': '100.66.0.7/16'}):
            with self.assertRaises((RegistrationError, ValueError)):
                Config.from_dict({**asdict(CONFIG), **change})

    def test_legacy_default_pair_preserves_original_document_and_labels(self):
        legacy = json.loads((ROOT / 'examples/node-registration.json').read_text())
        config = Config.from_dict(legacy)
        explicit = Config.from_dict({**legacy, 'cpu_allocation_ratio': 1, 'committed_vcpu': 0})
        self.assertEqual(config_document(config), legacy)
        self.assertEqual(config_document(explicit), legacy)
        physical = {'cpu_threads': 32, 'memory_mb': 65536, 'disk_gb': 1024}
        measured = '2026-01-01T00:00:00+00:00'
        self.assertEqual(capacity(physical, config, measured), capacity(physical, explicit, measured))
        self.assertEqual(capacity(physical, config, measured)['schema_version'], 1)
        self.assertNotIn('cpu_policy', capacity(physical, config, measured))

    def test_shared_budget_keeps_real_threads_and_subtracts_committed_vcpu_once(self):
        for threads, committed, expected in ((24, 17, 23), (32, 15, 41)):
            with self.subTest(threads=threads):
                config = replace(CONFIG, cpu_allocation_ratio=2, committed_vcpu=committed)
                result = capacity({'cpu_threads': threads, 'memory_mb': 65536, 'disk_gb': 1024}, config, utc_now().isoformat())
                self.assertEqual(result['schema_version'], 2)
                self.assertEqual(result['physical']['cpu_threads'], threads)
                self.assertEqual(result['reserved']['cpu_threads'], 4)
                self.assertEqual(result['cpu_policy'], {'allocation_ratio': 2, 'committed_vcpu': committed})
                self.assertEqual(result['allocatable'], {'cpu_threads': expected, 'memory_mb': 57344, 'disk_gb': 896})
                validate_capacity_document(result)
        config = replace(CONFIG, cpu_allocation_ratio=1, committed_vcpu=7)
        self.assertEqual(capacity({'cpu_threads': 32, 'memory_mb': 65536, 'disk_gb': 1024}, config, utc_now().isoformat())['allocatable']['cpu_threads'], 21)

    def test_optional_cpu_policy_pair_rejects_partial_unknown_or_noninteger_values(self):
        legacy = json.loads((ROOT / 'examples/node-registration.json').read_text())
        for value in ({**legacy, 'cpu_allocation_ratio': 2}, {**legacy, 'committed_vcpu': 0},
                      {**legacy, 'cpu_allocation_ratio': 2, 'committed_vcpu': 0, 'extra_cpu_field': 1}):
            with self.assertRaises(RegistrationError): Config.from_dict(value)
        for ratio, committed in ((True, 0), (2.0, 0), ('2', 0), (3, 0), (0, 0),
                                 (2, True), (2, 0.0), (2, '0'), (2, -1), (2, 2**63)):
            with self.subTest(ratio=ratio, committed=committed), self.assertRaises(RegistrationError):
                Config.from_dict({**legacy, 'cpu_allocation_ratio': ratio, 'committed_vcpu': committed})

    def test_protected_platform_threads_leave_only_student_shared_budget(self):
        for threads, committed, expected in ((24, 5, 19), (32, 3, 37)):
            config = replace(CONFIG, reserve_cpu_threads=12, cpu_allocation_ratio=2, committed_vcpu=committed)
            result = capacity({'cpu_threads': threads, 'memory_mb': 65536, 'disk_gb': 1024}, config, utc_now().isoformat())
            self.assertEqual(result['physical']['cpu_threads'], threads)
            self.assertEqual(result['reserved']['cpu_threads'], 12)
            self.assertEqual(result['allocatable']['cpu_threads'], expected)
            self.assertEqual(result['cpu_policy']['committed_vcpu'], committed)
            validate_capacity_document(result)

    def test_shared_nonpositive_overflow_and_tampered_labels_fail_closed(self):
        physical = {'cpu_threads': 32, 'memory_mb': 65536, 'disk_gb': 1024}
        config = replace(CONFIG, cpu_allocation_ratio=2, committed_vcpu=56)
        with self.assertRaises(RegistrationError): capacity(physical, config, utc_now().isoformat())
        config = replace(CONFIG, cpu_allocation_ratio=2, committed_vcpu=0)
        with self.assertRaises(RegistrationError): capacity({**physical, 'cpu_threads': 2**31}, config, utc_now().isoformat())
        with self.assertRaises(RegistrationError): capacity({**physical, 'disk_gb': 2**63}, config, utc_now().isoformat())
        large = capacity({**physical, 'cpu_threads': 2**31-1}, config, utc_now().isoformat())
        self.assertEqual(large['allocatable']['cpu_threads'], (2**31-1-4)*2)
        validate_capacity_document(large)
        from copy import deepcopy
        result = capacity(physical, config, utc_now().isoformat())
        for edit in (lambda x:x['cpu_policy'].update(allocation_ratio=True), lambda x:x['cpu_policy'].update(committed_vcpu=-1),
                     lambda x:x['cpu_policy'].update(unrecognized=0), lambda x:x['allocatable'].update(cpu_threads=55),
                     lambda x:x['reserved'].update(cpu_threads=32), lambda x:x.update(schema_version=True)):
            bad=deepcopy(result);edit(bad)
            with self.assertRaises(RegistrationError): validate_capacity_document(bad)
        evidence=report(config);evidence['placement_capacity']['cpu_policy']['allocation_ratio']=True
        with self.assertRaises(RegistrationError): validate_report(evidence)

    def test_registered_platform_vcpu_is_checked_against_shared_budget_and_uuid_is_preserved(self):
        config=replace(CONFIG, cpu_allocation_ratio=2, committed_vcpu=15, existing_public_id=PUBLIC_ID)
        evidence=report(config);before=snapshot(config, existing=True);before['allocated_vcpu']=41
        desired=preview(evidence,before)
        self.assertEqual(desired['cpu_threads'],32)
        self.assertEqual(desired['labels']['placement_capacity']['allocatable']['cpu_threads'],41)
        self.assertEqual(desired['public_id'],PUBLIC_ID)
        self.assertEqual(desired['memory_mb'],57344)
        self.assertEqual(desired['disk_capacity_gb'],1024)
        sql=apply_sql(config,before,desired)
        self.assertIn(') > 41 THEN',sql)
        self.assertIn('cpu_threads=32',sql)
        before['allocated_vcpu']=42
        with self.assertRaises(RegistrationError): preview(evidence,before)
        before['allocated_vcpu']=0;before['node']['status']='ACTIVE'
        with self.assertRaises(RegistrationError): preview(evidence,before)
        before['node']['status']='MAINTENANCE';before['node']['labels']['placement_capacity']=evidence['placement_capacity']
        self.assertEqual(preview(evidence,before)['public_id'],PUBLIC_ID)

    def test_reserves_cannot_consume_the_whole_node(self):
        with self.assertRaises(RegistrationError):
            capacity({'cpu_threads': 4, 'memory_mb': 65536, 'disk_gb': 1024}, CONFIG, utc_now().isoformat())

    def test_stale_or_tampered_collection_is_rejected(self):
        evidence = report()
        with self.assertRaises(RegistrationError):
            validate_report(evidence, utc_now() + timedelta(minutes=16))
        evidence['placement_capacity']['allocatable']['memory_mb'] += 1
        with self.assertRaises(RegistrationError):
            validate_report(evidence)

    def test_new_node_is_maintenance_and_existing_pool_is_mandatory(self):
        desired = preview(report(), snapshot())
        self.assertEqual(desired['status'], 'MAINTENANCE')
        self.assertEqual(desired['cpu_threads'], 32)
        self.assertEqual(desired['memory_mb'], 57344)
        self.assertEqual(desired['disk_capacity_gb'], 1024)
        self.assertEqual(desired['labels']['vm_nic_requirements'], {'schema_version': 1, 'mtu': 1370, 'firewall': True})
        for change in ({'pool': None}, {'pool': {**snapshot()['pool'], 'cidr': '198.18.0.0/16'}}):
            with self.assertRaises(RegistrationError):
                preview(report(), {**snapshot(), **change})

    def test_existing_status_uuid_topology_and_unrelated_labels_are_preserved(self):
        config = replace(CONFIG, existing_public_id=PUBLIC_ID, gpu_node=True)
        before = snapshot(config, existing=True)
        before['node']['status'] = 'OFFLINE'
        desired = preview(report(config), before)
        self.assertEqual(desired['status'], 'OFFLINE')
        self.assertEqual(desired['public_id'], PUBLIC_ID)
        self.assertTrue(desired['labels']['gpu'])
        self.assertEqual(desired['labels']['operator-label'], 'keep')
        self.assertNotIn('vm_nic_requirements', desired['labels'])
        before['node']['storage'] = 'other-storage'
        with self.assertRaises(RegistrationError):
            preview(report(config), before)

    def test_unknown_reservation_schemas_and_registration_metadata_are_preserved_by_refusal(self):
        config = replace(CONFIG, existing_public_id=PUBLIC_ID)
        for key, value in [('placement_capacity', {'schema_version': 2}), ('placement_capacity', None),
                           ('node_registration', 'unrecognized'), ('node_registration', None)]:
            before = snapshot(config, existing=True)
            before['node']['labels'][key] = value
            with self.assertRaises(RegistrationError):
                preview(report(config), before)
            self.assertEqual(before['node']['labels'][key], value)
        before = snapshot(config, existing=True)
        before['node']['labels']['placement_capacity'] = report(config)['placement_capacity']
        before['node']['labels']['placement_capacity']['allocatable']['disk_gb'] += 1
        with self.assertRaises(RegistrationError):
            preview(report(config), before)

    def test_gpu_role_is_explicit_and_cannot_change_during_reregistration(self):
        self.assertTrue(preview(report(replace(CONFIG, gpu_node=True)), snapshot())['labels']['gpu'])
        config = replace(CONFIG, existing_public_id=PUBLIC_ID, gpu_node=True)
        with self.assertRaises(RegistrationError):
            preview(report(config), snapshot(CONFIG, existing=True))

    def test_existing_nic_requirements_are_preserved_or_refused_without_reconfiguration(self):
        config = replace(CONFIG, existing_public_id=PUBLIC_ID)
        for value in [None, {'schema_version': 2, 'mtu': 1370, 'firewall': True},
                      {'schema_version': 1, 'mtu': 1500, 'firewall': True},
                      {'schema_version': 1, 'mtu': 1370, 'firewall': False}]:
            before = snapshot(config, existing=True)
            before['node']['labels']['vm_nic_requirements'] = value
            with self.assertRaises(RegistrationError):
                preview(report(config), before)
        before = snapshot(config, existing=True)
        before['node']['labels']['vm_nic_requirements'] = {'schema_version': 1, 'mtu': 1370, 'firewall': True}
        self.assertEqual(preview(report(config), before)['labels']['vm_nic_requirements'],
                         before['node']['labels']['vm_nic_requirements'])

    def test_existing_uuid_and_maintenance_are_required_for_a_capacity_change(self):
        with self.assertRaises(RegistrationError):
            preview(report(), snapshot(existing=True))
        config = replace(CONFIG, existing_public_id=PUBLIC_ID)
        before = snapshot(config, existing=True)
        before['node']['status'] = 'ACTIVE'
        with self.assertRaises(RegistrationError):
            preview(report(config), before)
        evidence = report(config)
        before['node']['labels']['placement_capacity'] = evidence['placement_capacity']
        self.assertEqual(preview(evidence, before)['status'], 'ACTIVE')
        before['node']['memory_mb'] = 60000
        with self.assertRaises(RegistrationError):
            preview(evidence, before)

    def test_wrong_database_and_excess_allocated_memory_are_rejected(self):
        for key, value in [('database', 'wrong'), ('system_identifier', '7600000000000000002'),
                           ('local_socket', False), ('primary', False), ('user', 'app')]:
            before = snapshot()
            before['identity'][key] = value
            with self.assertRaises(RegistrationError):
                preview(report(), before)
        config = replace(CONFIG, existing_public_id=PUBLIC_ID)
        before = snapshot(config, existing=True)
        before['allocated_memory_mb'] = 60000
        with self.assertRaises(RegistrationError):
            preview(report(config), before)
        for field, amount in [('allocated_vcpu', 29), ('allocated_disk_gb', 897)]:
            before = snapshot(config, existing=True)
            before[field] = amount
            with self.assertRaises(RegistrationError):
                preview(report(config), before)

    def test_default_registration_executes_only_read_only_sql(self):
        statements = []
        class DatabaseRunner(Runner):
            def postgres(self, config, sql):
                statements.append(sql)
                return snapshot(config)
        with patch('node_registration.os.geteuid', return_value=0), \
             patch('node_registration.socket.gethostname', return_value=CONFIG.database_hostname):
            result = register(report(), 'a' * 64, DatabaseRunner())
        self.assertEqual(result['mode'], 'dry-run')
        self.assertEqual(len(statements), 1)
        self.assertIn('BEGIN READ ONLY', statements[0])
        self.assertNotRegex(statements[0], r'(?i)\b(insert|update|delete|nextval)\b')


def retirement_fixture():
    now = utc_now()
    timestamp = (now - timedelta(seconds=2)).isoformat()
    cfg = replace(CONFIG, existing_public_id=PUBLIC_ID, reserve_cpu_threads=12,
                  cpu_allocation_ratio=2, committed_vcpu=0)
    before = snapshot(cfg, existing=True)
    del before['pool'], before['allocated_memory_mb'], before['allocated_vcpu'], before['allocated_disk_gb']
    before.update(busy=False, open_handoffs=0, managed=[{'vmid': 101, 'vcpu': 2, 'status': 'RUNNING'}])
    old_cfg = replace(cfg, committed_vcpu=5)
    old_capacity = capacity({'cpu_threads': 24, 'memory_mb': 65536, 'disk_gb': 1024}, old_cfg,
                            (now - timedelta(days=20)).isoformat())
    node = before['node']
    node.update(cpu_threads=24, updated_at='2026-11-02T00:00:00+00:00')
    node['labels'].update(placement_capacity=old_capacity, node_registration={'cluster': cfg.cluster})
    db = {'format': retirement.STAMP, 'observed_at_utc': timestamp, 'managed_qemu_vmids': [101], 'snapshot': before}
    boot = 'f49b7688-df8c-4854-9e8f-7916b6f51920'
    head = {'node': cfg.node, 'boot_id': boot}
    witness = {**head, 'schema_version': 1, 'observed_at_utc': timestamp,
               'db_inventory_sha256': retirement.digest(retirement.canonical(db)), 'managed_qemu_vmids': [101],
               'retired': [{'vmid': 102, 'vcpu': 5, 'evidence_sha256': 'd' * 64}]}
    policy_before = retirement.canonical({'node': cfg.node, 'committed_vcpu': 5})
    policy_after = retirement.canonical({'node': cfg.node, 'committed_vcpu': 0})
    old = {name: 'a' * 64 for name in retirement.ASSETS}
    old['policy'] = retirement.digest(policy_before)
    new = {**old, 'policy': retirement.digest(policy_after)}
    masks = {'host': '0,1,12,13', 'platform': '2-5,14-17', 'student': '6-11,18-23',
             'platform_cts': {}, 'topology_sha256': 'e' * 64, 'reserved_cpu_threads': 12,
             'allocation_ratio': 2, 'committed_vcpu': 5, 'allocatable_vcpu': 19}
    old_report = {**head, 'observed_at_utc': timestamp, 'kernel': '7.0.14-15-pve',
                  'guards': {'keep': True}, 'topology': list(range(24)), 'masks': masks,
                  'guests': [{'kind': 'qemu', 'template': False, 'vmid': 101, 'status': 'running'}]}
    new_report = {**old_report, 'masks': {**masks, 'committed_vcpu': 0, 'allocatable_vcpu': 24}}
    raw = {'before.json': retirement.canonical(old_report), 'after.json': retirement.canonical(new_report),
           'reservation-retirement.json': retirement.canonical(witness), 'rebind-prior/policy': policy_before,
           'rebind-candidate/policy': policy_after}
    witness_sha = retirement.digest(raw['reservation-retirement.json'])
    raw['rebind-candidate/authority'] = retirement.canonical({'schema_version': 1,
        'operation': 'installed-cpu-isolation-rebind', 'node': cfg.node, 'before': old,
        'candidate': {key: new[key] for key in ('program', 'policy')}, 'reservation_retirement_sha256': witness_sha})
    new['authority'] = retirement.digest(raw['rebind-candidate/authority'])
    raw['rebind-candidate/approval'] = retirement.canonical({'node': cfg.node,
        'authority_sha256': new['authority'], 'policy_sha256': new['policy'], 'program_sha256': new['program'],
        'persistent_boot_reapply': True, 'user_approval_ref': 'operator-test', 'user_approval_sha256': 'b' * 64,
        'window_start_utc': (now - timedelta(minutes=1)).isoformat(),
        'window_end_utc': (now + timedelta(minutes=1)).isoformat()})
    new['approval'] = retirement.digest(raw['rebind-candidate/approval'])
    raw['rebind-intent.json'] = retirement.canonical({**head, 'old': old, 'new': new,
        'reservation_retirement_sha256': witness_sha, 'unchanged_runtime_masks': True})
    raw['rebind-complete.json'] = retirement.canonical({**head, 'candidate': new,
        'reservation_retirement_sha256': witness_sha, 'actual_running_kernel': old_report['kernel'],
        'allocatable_vcpu': 24, 'runtime_masks_verified': True})
    proof = {**head, 'producer': 'pve-cpu-isolation-native-v1', 'observed_at_utc': timestamp,
             'policy_sha256': new['policy'], 'authority_sha256': new['authority'], 'program_sha256': new['program'],
             'observation_sha256': retirement.digest(raw['after.json']), 'masks': new_report['masks'],
             'userland_masks_equal': True, 'known_qemu_and_templates_enrolled': True, 'host_or_guest_changed': False}
    raw['installation-complete.json'] = retirement.canonical(proof)
    raw['activation-complete.json'] = retirement.canonical(proof)
    return cfg, db, raw, now


class CpuRetirementTests(unittest.TestCase):
    def test_only_two_cpu_leaves_change_including_unchanged_timestamps(self):
        cfg, db, proof, now = retirement_fixture()
        snapshot, desired = retirement.prove(cfg, retirement.canonical(db), proof, now)
        old_capacity = db['snapshot']['node']['labels']['placement_capacity']
        new_capacity = desired['labels']['placement_capacity']
        self.assertEqual(new_capacity['cpu_policy']['committed_vcpu'], 0)
        self.assertEqual(new_capacity['allocatable']['cpu_threads'], 24)
        restored = json.loads(json.dumps(desired))
        restored['labels']['placement_capacity']['cpu_policy']['committed_vcpu'] = old_capacity['cpu_policy']['committed_vcpu']
        restored['labels']['placement_capacity']['allocatable']['cpu_threads'] = old_capacity['allocatable']['cpu_threads']
        self.assertEqual(restored, snapshot['node'])
        self.assertNotIn('updated_at=', retirement.apply_sql(cfg, snapshot, desired))
        self.assertIn("to_regclass('public.vm_node_handoffs')", retirement.apply_sql(cfg, snapshot, desired))

    def test_wrong_owner_and_existing_jobs_are_rejected(self):
        for field, value in [('busy', True), ('open_handoffs', 1)]:
            cfg, db, proof, now = retirement_fixture()
            db['snapshot'][field] = value
            with self.assertRaises(RegistrationError):
                retirement.prove(cfg, retirement.canonical(db), proof, now)
        cfg, db, proof, now = retirement_fixture()
        with self.assertRaises(RegistrationError):
            retirement.prove(replace(cfg, existing_public_id=str(uuid.uuid4())), retirement.canonical(db), proof, now)
        db['snapshot']['node']['status'] = 'ACTIVE'
        with self.assertRaises(RegistrationError):
            retirement.prove(cfg, retirement.canonical(db), proof, now)

    def test_native_mask_guest_and_custody_drift_are_rejected(self):
        for filename, field, value in [('after.json', 'kernel', '7.0.14-32-pve'),
                ('after.json', 'guests', []), ('rebind-intent.json', 'unchanged_runtime_masks', False),
                ('installation-complete.json', 'userland_masks_equal', False),
                ('rebind-candidate/authority', 'reservation_retirement_sha256', 'd' * 64),
                ('rebind-candidate/approval', 'policy_sha256', 'd' * 64)]:
            cfg, db, proof, now = retirement_fixture()
            payload = retirement.decode(proof[filename]); payload[field] = value
            proof[filename] = retirement.canonical(payload)
            with self.assertRaises(RegistrationError):
                retirement.prove(cfg, retirement.canonical(db), proof, now)

    def test_before_row_drift_refuses_apply_without_writing(self):
        cfg, db, proof, now = retirement_fixture()
        before = retirement.canonical(db)
        actual = json.loads(json.dumps(db['snapshot']))
        actual['node']['memory_mb'] += 1

        class Drift(Runner):
            def postgres(self, config, sql):
                self_test.assertIn('BEGIN READ ONLY', sql)
                return actual

        self_test = self
        with patch('node_cpu_registration.check_host'), \
                patch('node_cpu_registration.protected_bytes', return_value=before), \
                patch('node_cpu_registration.evidence_files', return_value=(proof, 'e' * 64)):
            with self.assertRaisesRegex(RegistrationError, 'Current database differs'):
                retirement.retire(cfg, Path('/proof/before'), retirement.digest(before), Path('/proof'),
                                  'e' * 64, Drift(), apply=True)


@unittest.skipUnless(os.environ.get('PICKLE_TEST_POSTGRES_IMAGE'), 'opt in with an already present PostgreSQL image digest')
class PostgreSQLRegistrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        image = os.environ['PICKLE_TEST_POSTGRES_IMAGE']
        if not re.fullmatch(r'(?:[a-z0-9./:_-]+@)?sha256:[a-f0-9]{64}', image):
            raise RuntimeError('Use an explicit local PostgreSQL image digest')
        subprocess.run(['docker', 'image', 'inspect', image], check=True, capture_output=True)
        cls.container = 'node-registration-test-' + uuid.uuid4().hex
        subprocess.run(['docker', 'run', '--detach', '--rm', '--network', 'none', '--read-only',
                        '--name', cls.container, '--label', 'pickle.test=node-registration',
                        '--tmpfs', '/var/lib/postgresql:rw', '--tmpfs', '/var/run/postgresql:rw', '--tmpfs', '/tmp:rw',
                        '--env', 'POSTGRES_HOST_AUTH_METHOD=trust', '--env', 'PGDATA=/var/lib/postgresql/test-data', image],
                       check=True, capture_output=True)
        cls.addClassCleanup(lambda: subprocess.run(['docker', 'rm', '--force', cls.container], check=True, capture_output=True))
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            ready = subprocess.run(['docker', 'exec', cls.container, 'pg_isready', '-U', 'postgres'], capture_output=True)
            process = subprocess.run(['docker', 'exec', cls.container, 'cat', '/proc/1/comm'], capture_output=True, text=True)
            if ready.returncode == 0 and process.returncode == 0 and process.stdout.strip() == 'postgres':
                break
            time.sleep(0.2)
        else:
            raise RuntimeError('Disposable PostgreSQL did not start')
        cls.pg('CREATE DATABASE pickle_example;', database='postgres', parse=False)
        identifier = cls.pg('SELECT system_identifier::text FROM pg_control_system();', parse=False).strip()
        cls.config = replace(CONFIG, database_system_identifier=identifier)

    @classmethod
    def pg(cls, sql, *, database='pickle_example', parse=True, success=True):
        result = subprocess.run(['docker', 'exec', '-i', cls.container, 'psql', '-U', 'postgres', '-d', database,
                                 '-X', '-qAt', '-v', 'ON_ERROR_STOP=1', '-f', '-'], input=sql, text=True, capture_output=True)
        if success and result.returncode:
            raise AssertionError(result.stderr)
        if not success:
            return result
        return json.loads(result.stdout) if parse else result.stdout

    def setUp(self):
        self.pg('''DROP SCHEMA public CASCADE; CREATE SCHEMA public;
CREATE TYPE node_status AS ENUM ('ACTIVE','MAINTENANCE','OFFLINE');
CREATE TABLE ip_pools(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,name text UNIQUE NOT NULL,cidr cidr,gateway inet);
CREATE TABLE nodes(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,public_id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
 name text UNIQUE NOT NULL,api_host text,status node_status DEFAULT 'ACTIVE',cpu_threads integer,memory_mb integer,
 disk_capacity_gb bigint,vm_bridge text,storage text,ip_pool_id bigint REFERENCES ip_pools(id),labels jsonb DEFAULT '{}',updated_at timestamptz DEFAULT now());
CREATE TABLE vms(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,node_id bigint REFERENCES nodes(id),vcpu integer,
 memory_mb integer,disk_gb integer,status text,deleted_at timestamptz,proxmox_vmid integer,
 pending_power_action text,power_operation_id uuid,delete_kind text);
CREATE TABLE provisioning_tasks(vm_id bigint,status text);
CREATE TABLE vm_power_dispatches(vm_id bigint,terminal boolean);
CREATE TABLE vm_network_path_operations(vm_id bigint,phase text);
CREATE TABLE gpu_allocations(id bigint,vm_id bigint);
CREATE TABLE gpu_operations(allocation_id bigint,phase text);
CREATE TABLE relays(note text); INSERT INTO relays VALUES ('keep');
INSERT INTO ip_pools(name,cidr,gateway) VALUES ('guest-private','100.66.0.0/16','100.66.0.1');
''', parse=False)

    def test_preview_is_read_only_and_apply_preserves_pool_other_rows_and_identity(self):
        evidence = report(self.config)
        before = self.pg(snapshot_sql(self.config))
        desired = preview(evidence, before)
        untouched = self.pg('SELECT jsonb_build_object(\'pool\',(SELECT to_jsonb(p) FROM ip_pools p),\'relay\',(SELECT to_jsonb(r) FROM relays r));')
        applied = self.pg(apply_sql(self.config, before, desired))['node']
        self.assertEqual(applied['id'], 1)
        self.assertEqual(applied['status'], 'MAINTENANCE')
        self.assertEqual(applied['disk_capacity_gb'], 1024)
        self.pg("UPDATE nodes SET status='OFFLINE',labels=labels || '{\"gpu\":true,\"operator\":\"keep\"}'::jsonb;", parse=False)
        config = replace(self.config, existing_public_id=applied['public_id'], gpu_node=True)
        before = self.pg(snapshot_sql(config))
        before['node']['labels']['operator'] = "$node_registration$; arbitrary note 'quoted'"
        encoded = json.dumps(before['node']['labels']).replace("'", "''")
        self.pg("UPDATE nodes SET labels='" + encoded + "'::jsonb;", parse=False)
        before = self.pg(snapshot_sql(config))
        desired = preview(report(config), before)
        updated = self.pg(apply_sql(config, before, desired))['node']
        self.assertEqual((updated['id'], updated['public_id'], updated['status']), (applied['id'], applied['public_id'], 'OFFLINE'))
        self.assertTrue(updated['labels']['gpu'])
        self.assertEqual(updated['labels']['operator'], "$node_registration$; arbitrary note 'quoted'")
        self.assertEqual(untouched, self.pg('SELECT jsonb_build_object(\'pool\',(SELECT to_jsonb(p) FROM ip_pools p),\'relay\',(SELECT to_jsonb(r) FROM relays r));'))

    def test_concurrent_row_change_rolls_back_without_overwriting_it(self):
        evidence = report(self.config)
        before = self.pg(snapshot_sql(self.config))
        desired = preview(evidence, before)
        self.pg("UPDATE ip_pools SET gateway='100.66.0.2';", parse=False)
        failed = self.pg(apply_sql(self.config, before, desired), success=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.pg('SELECT count(*) FROM nodes;'), 0)
        self.assertEqual(self.pg("SELECT to_jsonb(host(gateway)) FROM ip_pools;"), '100.66.0.2')

    def test_cpu_scope_ignores_deleted_history_checks_handoffs_and_keeps_original_row_shape(self):
        previous = replace(self.config, reserve_cpu_threads=12, cpu_allocation_ratio=2, committed_vcpu=5)
        old = self.pg(snapshot_sql(previous))
        node = self.pg(apply_sql(previous, old, preview(report(previous), old)))['node']
        config = replace(previous, committed_vcpu=0, existing_public_id=node['public_id'])
        self.pg("""
            INSERT INTO vms(node_id,vcpu,memory_mb,disk_gb,status,proxmox_vmid,delete_kind,deleted_at)
            VALUES (1,2,512,8,'RUNNING',101,NULL,NULL), (1,5,512,8,'DELETED',102,'SELF',now());
        """, parse=False)
        before = self.pg(retirement.snapshot_sql(config))
        self.assertEqual(before['managed'], [{'vmid': 101, 'vcpu': 2, 'status': 'RUNNING'}])
        self.assertFalse(before['busy'])
        self.assertEqual(before['open_handoffs'], 0)
        desired = json.loads(json.dumps(before['node']))
        cap = desired['labels']['placement_capacity']
        cap['cpu_policy']['committed_vcpu'] = 0
        cap['allocatable']['cpu_threads'] = 40
        sql = retirement.apply_sql(config, before, desired)
        self.pg('CREATE TABLE vm_node_handoffs(closed_at timestamptz); INSERT INTO vm_node_handoffs VALUES (NULL);', parse=False)
        self.assertEqual(self.pg(retirement.snapshot_sql(config))['open_handoffs'], 1)
        self.assertNotEqual(self.pg(sql, success=False).returncode, 0)
        self.assertEqual(self.pg(retirement.snapshot_sql(config))['node'], node)
        self.pg('UPDATE vm_node_handoffs SET closed_at=now();', parse=False)
        self.assertEqual(self.pg(sql), desired)
        self.assertEqual(self.pg(retirement.snapshot_sql(config)), {**before, 'node': desired})


if __name__ == '__main__':
    unittest.main()
