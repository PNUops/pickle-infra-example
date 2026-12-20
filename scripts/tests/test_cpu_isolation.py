#!/usr/bin/env python3
"""Meaningful offline refusal tests for whole-SMT boundaries and start gates."""
import copy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import cpu_isolation as c


def policy(cores=12):
    return {'schema_version': 1, 'node': 'node-example', 'physical_cores': cores,
            'host_core_ids': [0, 1], 'platform_core_ids': [2, 3, 4, 5],
            'platform_cts': [{'vmid': 200, 'cores': 2, 'core_ids': [2]},
                             {'vmid': 201, 'cores': 4, 'core_ids': [3, 4]}],
            'parked_ct_ids': [], 'committed_vcpu': 5 if cores == 12 else 3,
            'expected_kernel': '7.0.14-15-pve', 'expected_pve_release': '9.2.11',
            'expected_systemd_major': 257, 'required_code_sha256': {p: 'a' * 64 for p in c.CODE_PATHS},
            'clone_inheritance_review_ref': 'fixture code-only review; no native approval'}


def topology(cores=12):
    return [{'cpu': cpu, 'core': cpu % cores, 'socket': 0, 'online': True,
             'siblings': f'{cpu % cores},{cpu % cores + cores}'} for cpu in range(cores * 2)]


def observation(config=None):
    config = config or policy()
    masks = c.derive(config, topology(config['physical_cores']))
    group = lambda x: {'cpuset.cpus': x, 'cpuset.cpus.effective': x,
                        'cpuset.cpus.exclusive': x, 'cpuset.cpus.exclusive.effective': x,
                        'cpuset.cpus.partition': 'member', 'direct_process_count': 0,
                        'cgroup.subtree_control': 'cpuset', 'thread_cpu_sets': []}
    groups = {name: group(masks['host']) for name in c.CONTROL_NAMES}
    groups['lxc'] = group(masks['platform']); groups['lxc']['cpuset.cpus.partition'] = 'root'
    groups['qemu.slice'] = group(masks['student'])
    guests = []
    for ct in config['platform_cts']:
        mask = masks['platform_cts'][str(ct['vmid'])]
        guests.append({'kind': 'lxc', 'vmid': ct['vmid'], 'cores': ct['cores'], 'status': 'running',
                       'onboot': 0, 'template': False, 'cpuset': mask, 'hookscript': None})
        for name in ('lxc/' + str(ct['vmid']), 'lxc/' + str(ct['vmid']) + '/ns'):
            groups[name] = group(mask)
            groups[name]['thread_cpu_sets'] = [mask]
    guests.append({'kind': 'qemu', 'vmid': 100001, 'status': 'running', 'template': False,
                   'affinity': None, 'hookscript': c.HOOK_VOLUME})
    return {'node': config['node'], 'kernel': config['expected_kernel'], 'pve_release': config['expected_pve_release'],
            'systemd_major': 257, 'observed_at_utc': datetime.now(timezone.utc).isoformat(),
            'boot_id': '935dd91e-dca3-4e23-80fc-c28597b9a8c9', 'topology': topology(config['physical_cores']),
            'masks': masks, 'required_code_sha256': config['required_code_sha256'],
            'guests': guests, 'cgroups': groups,
            'installed_files': {'program_sha256': 'b' * 64, 'hook_sha256': c.sha(c.hook_bytes('b' * 64))},
            'host_or_guest_changed': False,
            'inventory': {'scope_vmids': [100001], 'qemu_process_vmids': [100001],
                          'vhost_scan_complete': True, 'thread_scan_complete': True,
                          'threads': [{'vmid': 100001, 'tid': 17, 'start_ticks': 8192,
                                       'kind': 'qemu', 'cgroup': '/qemu.slice/100001.scope',
                                       'allowed_cpus': masks['student']}]}}


class CpuIsolationTests(unittest.TestCase):
    def test_file_verify_excludes_synthesized_init_scope_without_removing_runtime_scope_controls(self):
        def native_verify_model(argv):
            if 'init.scope' in argv:
                raise c.IsolationError('Unit init.scope not found.')
            return ''
        with patch.object(c, 'command', side_effect=native_verify_model) as run:
            c.verify_control_units()
        args = run.call_args[0][0]
        self.assertEqual(args[:2], ['systemd-analyze', 'verify'])
        self.assertIn('qemu.slice', args)
        self.assertIn('pve-container@200.service', args)
        _, files = c.render(policy(), topology(), b'closed CPU program model')
        self.assertIn(b'[Scope]\nAllowedCPUs=', files['/etc/systemd/system/init.scope.d/90-pickle-cpu-isolation.conf'])
        self.assertIn('init.scope', c.CONTROL_NAMES)
        bad = observation()
        bad['cgroups']['init.scope']['cpuset.cpus.effective'] = '0-23'
        with self.assertRaises(c.IsolationError):
            c.verify(policy(), bad, authority_sha256='d' * 64)

    def test_storage_capability_order_is_canonical_without_hiding_real_config_drift(self):
        before = {'type': 'dir', 'path': '/var/lib/vz', 'content': 'import,iso,vztmpl,backup',
                  'digest': 'a' * 40, 'disable': 0}
        reordered = before | {'content': 'backup,vztmpl,iso,import'}
        self.assertEqual(c.storage_projection(before), c.storage_projection(reordered))
        self.assertEqual(before['content'], 'import,iso,vztmpl,backup')
        self.assertEqual(c.storage_projection(before)['content'], 'backup,import,iso,vztmpl')
        with_snippets = before | {'content': 'snippets,backup,import,iso,vztmpl'}
        self.assertEqual(c.storage_projection(with_snippets)['content'], 'backup,import,iso,snippets,vztmpl')
        for key, value in (('digest', 'b' * 40), ('path', '/foreign'), ('disable', 1)):
            self.assertNotEqual(c.storage_projection(before), c.storage_projection(reordered | {key: value}))

    def test_storage_capabilities_reject_duplicate_missing_extra_and_untyped_values(self):
        base = {'type': 'dir', 'path': '/var/lib/vz', 'digest': 'a' * 40}
        for value in ('backup,import,iso', 'backup,import,iso,vztmpl,images',
                      'backup,backup,import,iso,vztmpl', 'backup,import,iso,vztmpl,',
                      'backup, import,iso,vztmpl', None, ['backup', 'import', 'iso', 'vztmpl'], True):
            with self.subTest(value=value), self.assertRaises(c.IsolationError):
                c.storage_projection(base | {'content': value})

    def existing_dropins(self):
        controls = {group: {} for group in c.DROPIN_GROUPS}
        metadata = {group: {} for group in c.DROPIN_GROUPS}
        name = 'example-production-network.conf'
        controls['pve-guests.service'][name] = c.EXISTING_DROPINS['pve-guests.service'][name]
        metadata['pve-guests.service'][name] = {'uid': 0, 'gid': 0, 'mode': 0o600, 'nlink': 1,
            'dev': 1, 'ino': 22, 'mtime_ns': 33, 'ctime_ns': 44}
        return {'systemd_dropins': controls, 'systemd_dropin_metadata': metadata}

    def test_only_exact_existing_network_override_with_original_custody_is_admitted(self):
        before = self.existing_dropins()
        c.permitted_existing_dropins(before)
        for edit in (lambda r: r['systemd_dropins']['pve-guests.service'].update({'foreign.conf': 'a' * 64}),
                     lambda r: r['systemd_dropins']['pve-guests.service'].update({'example-production-network.conf': 'a' * 64}),
                     lambda r: r['systemd_dropin_metadata']['pve-guests.service']['example-production-network.conf'].update(mode=0o644),
                     lambda r: r['systemd_dropin_metadata']['pve-guests.service']['example-production-network.conf'].update(nlink=2),
                     lambda r: r['systemd_dropin_metadata']['pve-guests.service']['example-production-network.conf'].update(uid=False)):
            bad = copy.deepcopy(before); edit(bad)
            with self.subTest(edit=edit), self.assertRaises(c.IsolationError): c.permitted_existing_dropins(bad)

    def test_cpu_install_preserves_network_override_and_rejects_deleted_replaced_or_extra_files(self):
        before = self.existing_dropins()
        _, files = c.render(policy(), topology(), b'closed CPU program model')
        after = copy.deepcopy(before)
        for group in c.DROPIN_GROUPS:
            path = '/etc/systemd/system/' + group + '.d/' + c.CPU_DROPIN
            after['systemd_dropins'][group][c.CPU_DROPIN] = c.sha(files[path])
            after['systemd_dropin_metadata'][group][c.CPU_DROPIN] = {'uid': 0, 'mode': 0o644}
        c.preserved_dropins(before, after, files)
        for edit in (lambda r: r['systemd_dropins']['pve-guests.service'].pop('example-production-network.conf'),
                     lambda r: r['systemd_dropins']['pve-guests.service'].update({'example-production-network.conf': 'b' * 64}),
                     lambda r: r['systemd_dropin_metadata']['pve-guests.service']['example-production-network.conf'].update(ino=23),
                     lambda r: r['systemd_dropins']['qemu.slice'].update({'foreign.conf': 'a' * 64}),
                     lambda r: r['systemd_dropins']['qemu.slice'].update({c.CPU_DROPIN: 'a' * 64})):
            bad = copy.deepcopy(after); edit(bad)
            with self.subTest(edit=edit), self.assertRaises(c.IsolationError): c.preserved_dropins(before, bad, files)

    def test_budget_protects_whole_host_and_platform_pairs_before_sharing(self):
        for physical, expected in ((12, 19), (16, 37)):
            result = c.derive(policy(physical), topology(physical))
            self.assertEqual(result['allocatable_vcpu'], expected)
            self.assertEqual(len(c.cpus(result['host'])), 4)
            self.assertEqual(len(c.cpus(result['platform'])), 8)
            self.assertFalse(c.cpus(result['platform']) & c.cpus(result['student']))

    def test_mixed_missing_offline_duplicate_and_multisocket_smt_are_refused(self):
        for edit in (lambda x: x[2].update(siblings='2,15'), lambda x: x.pop(),
                     lambda x: x[2].update(online=False), lambda x: x[2].update(socket=1),
                     lambda x: x[2].update(cpu=1), lambda x: x[2].update(core=3)):
            bad = topology(); edit(bad)
            with self.subTest(edit=edit), self.assertRaises(c.IsolationError): c.derive(policy(), bad)

    def test_overlap_nonwhole_cores_unknown_keys_and_bool_inputs_are_refused(self):
        for edit in (lambda x:x.update(platform_core_ids=[1, 2, 3, 4]),
                     lambda x:x['platform_cts'][0].update(core_ids=[0]),
                     lambda x:x['platform_cts'][0].update(cores=4),
                     lambda x:x.update(committed_vcpu=True), lambda x:x.update(unknown=1),
                     lambda x:x.update(expected_systemd_major=True),
                     lambda x:x.update(parked_ct_ids=[200]), lambda x:x.update(expected_kernel='6.8.0')):
            bad = policy(); edit(bad)
            with self.subTest(edit=edit), self.assertRaises(c.IsolationError): c.validate_config(bad)

    def test_native_summary_is_bound_to_full_observation_and_has_no_io_claim(self):
        report = observation()
        result = c.verify(policy(), report, authority_sha256='d'*64)
        self.assertEqual(result['observation_sha256'], c.sha(c.canonical(report)))
        self.assertFalse(result['irq_and_kernel_workers_verified'])
        self.assertFalse(result['global_hook_for_arbitrary_unenrolled_qemu'])
        self.assertFalse(result['performance_or_full_protection_claim'])

    def test_stale_runtime_pins_topology_digest_and_foreign_guest_class_fail(self):
        for edit in (lambda x:x.update(observed_at_utc=(datetime.now(timezone.utc)-timedelta(minutes=6)).isoformat()),
                     lambda x:x.update(kernel='7.1.0'), lambda x:x['required_code_sha256'].update({c.CODE_PATHS[0]:'c'*64}),
                     lambda x:x['masks'].update(host='0,1,2,3'),
                     lambda x:x['guests'][0].update(vmid=299), lambda x:x['guests'][0].update(cores=4)):
            bad = copy.deepcopy(observation()); edit(bad)
            with self.subTest(edit=edit), self.assertRaises(c.IsolationError): c.verify(policy(), bad, authority_sha256='d'*64)

    def test_kernel_policy_admits_only_explicit_reviewed_versions_and_exact_code_pins(self):
        previous = policy()
        candidate = '7.0.14-32-pve'
        upgraded = previous | {'expected_kernel': candidate}
        transitional = previous | {'schema_version': 2, 'expected_kernel_alternatives': [candidate]}
        for config, kernel in ((previous, previous['expected_kernel']), (upgraded, candidate),
                               (transitional, previous['expected_kernel']), (transitional, candidate)):
            with self.subTest(config=config, kernel=kernel):
                report = observation(config) | {'kernel': kernel}
                self.assertEqual(c.validate_observation(config, report), report['masks'])
        for alternate in ([], candidate, [previous['expected_kernel']], ['7.0.14-31-pve'],
                          [candidate, '7.0.14-33-pve'], [True]):
            with self.subTest(alternate=alternate), self.assertRaises(c.IsolationError):
                c.validate_config(transitional | {'expected_kernel_alternatives': alternate})
        with self.assertRaisesRegex(c.IsolationError, 'policy field'):
            c.validate_config(previous | {'expected_kernel_alternatives': [candidate]})
        with self.assertRaisesRegex(c.IsolationError, 'kernel/PVE/systemd'):
            c.validate_config(upgraded | {'expected_pve_release': '9.3.1'})
        for config, edit in ((previous, {'kernel': candidate}), (transitional, {'kernel': '7.0.14-33-pve'}),
                             (transitional, {'pve_release': '9.3.1'}),
                             (upgraded, {'required_code_sha256': {}})):
            with self.subTest(edit=edit), self.assertRaises(c.IsolationError):
                c.validate_observation(config, observation(config) | edit)

    def test_pre_start_preserves_local_enrollment_and_all_target_boundary_checks(self):
        config = policy()
        report = observation(config)
        with patch.object(c, 'installed_custody') as custody, patch.object(c, 'observe', return_value=report), \
             patch.object(c, 'read', return_value=b'protected authority'), \
             patch.object(c, 'command', return_value='active'), patch.object(c, 'verify_incoming_qemu') as incoming:
            with patch.dict(c.os.environ, {'PVE_MIGRATED_FROM': ''}):
                c.native_start(config, 'qemu', 100001)
                with self.assertRaisesRegex(c.IsolationError, 'not enrolled'):
                    c.native_start(config, 'qemu', 100002)
            incoming.assert_not_called()
            with patch.dict(c.os.environ, {'PVE_MIGRATED_FROM': 'source-example'}):
                c.native_start(config, 'qemu', 100002)
                incoming.assert_called_once_with(config['node'], 'source-example', 100002, report['masks']['student'])
                incoming.reset_mock()
                with self.assertRaisesRegex(c.IsolationError, 'local configuration'):
                    c.native_start(config, 'qemu', 100001)
                report['cgroups']['qemu.slice']['cpuset.cpus.effective'] = '0,1'
                with self.assertRaises(c.IsolationError):
                    c.native_start(config, 'qemu', 100002)
            incoming.assert_not_called()
            self.assertEqual(custody.call_count, 5)

    def test_pre_start_retries_census_disagreement_and_refuses_wrong_masks(self):
        config = policy()
        for kind, vmid in (('lxc', 200), ('qemu', 100001)):
            steady = observation(config)
            unstable = copy.deepcopy(steady)
            unstable['inventory']['scope_vmids'] = []
            unsafe = copy.deepcopy(steady)
            unsafe['cgroups']['qemu.slice']['cpuset.cpus.effective'] = '0,1'
            with self.subTest(kind=kind), patch.object(c, 'installed_custody') as custody, \
                 patch.object(c, 'command', return_value='active'), \
                 patch.object(c, 'read', return_value=b'protected authority'), \
                 patch.dict(c.os.environ, {'PVE_MIGRATED_FROM': ''}), \
                 patch.object(c.time, 'sleep') as wait, \
                 patch.object(c, 'observe', side_effect=[unstable, steady]) as observe:
                c.native_start(config, kind, vmid)
                self.assertEqual(observe.call_count, 2)
                wait.assert_called_once()
                custody.assert_called_once()
                observe.reset_mock()
                wait.reset_mock()
                observe.side_effect = [unsafe]
                with self.assertRaisesRegex(c.IsolationError, 'Parent CPU inheritance'):
                    c.native_start(config, kind, vmid)
                observe.assert_called_once()
                wait.assert_not_called()
                observe.reset_mock()
                observe.side_effect = [unstable] * c.BOOT_CENSUS_ATTEMPTS
                with self.assertRaises(c.CensusChanged):
                    c.native_start(config, kind, vmid)
                self.assertEqual(observe.call_count, c.BOOT_CENSUS_ATTEMPTS)

    def test_serial_guest_start_drop_in_has_the_cpu_installer_pin(self):
        name = '95-pickle-serial-guest-start.conf'
        path = Path(__file__).resolve().parents[2] / 'hosts/production/systemd/pve-guests.service.d' / name
        self.assertEqual(c.EXISTING_DROPINS['pve-guests.service'][name], c.sha(path.read_bytes()))
        before = self.existing_dropins()
        before['systemd_dropins']['pve-guests.service'][name] = c.sha(path.read_bytes())
        before['systemd_dropin_metadata']['pve-guests.service'][name] = {
            'uid': 0, 'gid': 0, 'mode': 0o600, 'nlink': 1}
        c.permitted_existing_dropins(before)

    def test_incoming_requires_unique_running_locked_source_and_exact_config_custody(self):
        vmid = 100002
        source = 'source-example'
        target = 'target-example'
        raw = b'lock: migrate\nhookscript: local:snippets/pickle-cpu-isolation-hook.py\n'
        digest = hashlib.sha1(raw, usedforsecurity=False).hexdigest()
        valid = {'digest': digest, 'lock': 'migrate', 'hookscript': c.HOOK_VOLUME,
                 'affinity': '6,7', 'template': False}
        upid = f'UPID:{source}:00000001:100000002:00000003:qmigrate:{vmid}:root@pam:'
        task = {'upid': upid, 'node': source, 'type': 'qmigrate', 'id': str(vmid)}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_path = root / 'nodes' / source / 'qemu-server' / f'{vmid}.conf'
            source_path.parent.mkdir(parents=True)
            source_path.write_bytes(raw)
            vmlist = root / '.vmlist'
            owner = {'node': source, 'type': 'qemu'}
            def record(value):
                vmlist.write_text(json.dumps({'version': 1, 'ids': {str(vmid): value}}))
            def check():
                c.verify_incoming_qemu(target, source, vmid, '6,7,18,19')
            def native(argv):
                if argv[0] == 'perl':
                    self.assertEqual(argv[-2:], [str(vmid), source])
                    self.assertIn('PVE::QemuConfig->load_config($vmid, $source)', argv[-3])
                    return json.dumps(valid)
                api = f'/nodes/{source}'
                if argv[2] == f'{api}/qemu/{vmid}/status/current':
                    return json.dumps({'status': 'running'})
                if argv[2] == f'{api}/tasks':
                    self.assertEqual(argv[3:11], ['--source', 'active', '--typefilter', 'qmigrate',
                                                  '--vmid', str(vmid), '--limit', '2'])
                    return json.dumps([task])
                self.assertEqual(argv[:3], ['pvesh', 'get', f'{api}/tasks/{upid}/status'])
                return json.dumps(task | {'status': 'running'})
            record(owner)
            # Temp directories cannot model the native root-only pmxcfs ancestors.
            with patch.object(c, 'PMXCFS', root), \
                 patch.object(c, 'read', side_effect=lambda path, **options: path.read_bytes()), \
                 patch.object(c, 'command', side_effect=native) as command:
                check()
                self.assertEqual(command.call_count, 4)
                for invalid_owner in ({'node': target, 'type': 'qemu'}, {'node': source, 'type': 'lxc'}):
                    record(invalid_owner)
                    with self.assertRaisesRegex(c.IsolationError, 'owner differs'):
                        check()
                record(owner)
                for kind in ('lxc', 'qemu-server'):
                    duplicate = root / 'nodes' / target / kind / f'{vmid}.conf'
                    duplicate.parent.mkdir(parents=True)
                    duplicate.write_bytes(raw)
                    with self.assertRaisesRegex(c.IsolationError, 'owner differs'):
                        check()
                    duplicate.unlink()
                for key, value in (('lock', None), ('lock', 'backup'), ('hookscript', None),
                                   ('template', True), ('affinity', '0,6'), ('digest', 'bad')):
                    with self.subTest(key=key, value=value):
                        command.side_effect = [json.dumps(valid | {key: value})]
                        with self.assertRaises(c.IsolationError):
                            check()
                command.side_effect = [json.dumps(valid), json.dumps({'status': 'stopped'})]
                with self.assertRaisesRegex(c.IsolationError, 'running source'):
                    check()
                current = json.dumps({'status': 'running'})
                invalid_tasks = ([], [task, task], [task | {'endtime': 10}],
                                 [task | {'node': target}], [task | {'type': 'qmstart'}],
                                 [task | {'upid': upid.replace(f':{vmid}:', ':100009:')}])
                for entries in invalid_tasks:
                    with self.subTest(entries=entries), self.assertRaisesRegex(c.IsolationError, 'migration task'):
                        command.side_effect = [json.dumps(valid), current, json.dumps(entries)]
                        check()
                for edit in ({'status': 'stopped'}, {'id': '100009'}, {'upid': 'another'}):
                    with self.subTest(worker=edit), self.assertRaisesRegex(c.IsolationError, 'worker is not running'):
                        worker = task | {'status': 'running'} | edit
                        command.side_effect = [json.dumps(valid), current, json.dumps([task]), json.dumps(worker)]
                        check()
                def changed(argv):
                    result = native(argv)
                    if argv[0] == 'pvesh' and argv[2].endswith('/status'):
                        source_path.write_bytes(raw + b'cores: 2\n')
                    return result
                command.side_effect = changed
                with self.assertRaisesRegex(c.IsolationError, 'changed during admission'):
                    check()
                with self.assertRaisesRegex(c.IsolationError, 'Invalid incoming QEMU source'):
                    c.verify_incoming_qemu(target, '../' + source, vmid, '6,7')

    def test_invalid_degraded_exclusive_effective_and_thread_escape_fail(self):
        for edit in (lambda x:x['cgroups']['lxc'].update({'cpuset.cpus.partition':'root invalid (hotplug)'}),
                     lambda x:x['cgroups']['lxc'].update({'cpuset.cpus.partition':'isolated'}),
                     lambda x:x['cgroups']['lxc'].update({'cpuset.cpus.exclusive.effective':'2,3'}),
                     lambda x:x['cgroups']['qemu.slice'].update({'cpuset.cpus.effective':'0,1'}),
                     lambda x:x['cgroups']['system.slice'].update({'cpuset.cpus':'0,1'}),
                     lambda x:x['cgroups']['lxc/200/ns'].update({'cpuset.cpus.effective':'0,1'}),
                     lambda x:x['cgroups']['lxc/200'].update(thread_cpu_sets=[]),
                     lambda x:x['inventory']['threads'][0].update(kind='vhost'),
                     lambda x:x['inventory']['threads'][0].update(allowed_cpus='2,14')):
            bad=observation(); edit(bad)
            with self.subTest(edit=edit), self.assertRaises(c.IsolationError): c.verify(policy(),bad, authority_sha256='d'*64)

    def test_missing_foreign_hooks_and_duplicate_incomplete_tids_fail(self):
        for edit in (lambda x:x['guests'][-1].update(hookscript=None),
                     lambda x:x['installed_files'].update(hook_sha256='c'*64),
                     lambda x:x['inventory'].update(vhost_scan_complete=False),
                     lambda x:x['inventory'].update(scope_vmids=[]),
                     lambda x:x['inventory'].update(threads=[]),
                     lambda x:x['inventory']['threads'].append(copy.deepcopy(x['inventory']['threads'][0]))):
            bad=observation(); edit(bad)
            with self.subTest(edit=edit), self.assertRaises(c.IsolationError): c.verify(policy(),bad, authority_sha256='d'*64)

    def test_boot_and_per_start_hooks_are_distinct_and_original_guards_are_closed(self):
        manifest, files=c.render(policy(),topology(),b'guarded program fixture')
        self.assertIn(b'AllowedCPUs=',files['/etc/systemd/system/qemu.slice.d/90-pickle-cpu-isolation.conf'])
        self.assertIn(b'lxc-pre-start --vmid %i',files['/etc/systemd/system/pve-container@.service.d/90-pickle-cpu-isolation.conf'])
        self.assertIn(b"sys.argv[2]=='pre-start'",files[str(c.HOOK_PATH)])
        self.assertIn(c.sha(b'guarded program fixture').encode(),files[str(c.HOOK_PATH)])
        self.assertFalse(c.INSTALL_REVIEWED);self.assertFalse(c.APPLY_REVIEWED)
        with self.assertRaises(c.IsolationError): c.apply_parents(policy())
        with self.assertRaises(c.IsolationError): c.install(policy(),{},b'',b'',b'')

    def test_exclusive_candidate_preserves_existing_and_never_replays(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'candidate'
            c.exclusive(p,b'original')
            with self.assertRaises(FileExistsError): c.exclusive(p,b'replacement')
            self.assertEqual(p.read_bytes(),b'original')

    def test_mutator_has_native_lock_file_cas_and_no_source_start(self):
        g={'vmid':200,'config_sha256':'c'*64,'cores':2}
        with patch.object(c,'INSTALL_REVIEWED',True),patch.object(c,'command',return_value='') as run:
            c.mutate_guest('node-example',g,cpuset='2,14',deadline_epoch=9999999999)
        argv=run.call_args[0][0]
        self.assertIn('lock_config',argv[2]);self.assertIn('sha256_hex',argv[2])
        self.assertIn('foreign cpuset',argv[2]);self.assertNotIn('start',argv[2])
        self.assertIn('Time::HiRes::time() >= $deadline',argv[2])

    def test_window_is_rechecked_before_each_parent_effect(self):
        calls=[]
        def authorization():
            calls.append('check')
            if len(calls)==9: raise c.IsolationError('expired fixture window')
        with patch.object(c,'APPLY_REVIEWED',True), patch.object(c,'native_topology',return_value=topology()), \
             patch.object(c,'CG') as cg, patch.object(c,'cgroup_state',return_value={'direct_process_count':0}), \
             patch.object(c,'write_cgroup') as write:
            with self.assertRaises(c.IsolationError): c.apply_parents(policy(),authorization_check=authorization)
        self.assertEqual(write.call_count,1)
        self.assertEqual(write.call_args[0][:2],('system.slice','cpuset.cpus'))

    def test_storage_effect_checks_cas_and_deadline_inside_shared_lock(self):
        before={'storage_config_sha256':'a'*64,'storage':{'digest':'b'*40}}
        with patch.object(c,'INSTALL_REVIEWED',True),patch.object(c,'command',return_value='') as run:
            c.add_snippets(before,9999999999)
        source=run.call_args[0][0][2]
        self.assertIn('lock_storage_config',source)
        self.assertIn('Time::HiRes::time() >= $deadline',source)
        self.assertIn("$local->{content}->{snippets}=1",source)
        self.assertNotIn('delete',source)

    def test_complete_census_includes_kernel_helpers_without_exe_and_refuses_disappearance(self):
        real_path=Path
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cg=root/'cgroup';proc=root/'proc'
            (cg/'qemu.slice/100001.scope').mkdir(parents=True)
            (cg/'qemu.slice/100001.scope/cgroup.threads').write_text('17\n')
            for pid,comm,group in ((17,'kvm','/qemu.slice/100001.scope'),(23,'vhost-17','/system.slice')):
                base=proc/str(pid);task=base/'task'/str(pid);task.mkdir(parents=True)
                (base/'stat').write_text(str(pid)+' (fixture) '+' '.join(['S']+['0']*18+['8192']))
                (base/'cgroup').write_text('0::'+group+'\n')
                (task/'comm').write_text(comm+'\n');(task/'cgroup').write_text('0::'+group+'\n')
            def path(value):
                text=str(value)
                return proc if text=='/proc' else proc/text[6:] if text.startswith('/proc/') else real_path(value)
            def executable(value):
                if '/17/exe' in str(value): return '/usr/bin/kvm'
                raise FileNotFoundError('kernel helper has no exe')
            with patch.object(c,'CG',cg),patch.object(c,'Path',side_effect=path), \
                 patch.object(c.os,'readlink',side_effect=executable), \
                 patch.object(c.os,'sched_getaffinity',return_value={6,18},create=True):
                with self.assertRaisesRegex(c.IsolationError, 'vhost helper') as forbidden:
                    c.qemu_inventory()
                self.assertNotIsInstance(forbidden.exception, c.CensusChanged)
                (proc/'23/task/23/comm').write_text('fixture-host\n')
                result=c.qemu_inventory()
                self.assertEqual(result['threads'][0]['allowed_cpus'],'6,18')
                selected_birth = iter((8192, 8193))
                with patch.object(c, 'proc_start', side_effect=lambda tid: next(selected_birth) if tid == 17 else 8192):
                    with self.assertRaisesRegex(c.CensusChanged, 'identity changed'):
                        c.qemu_inventory()
                (proc/'17/cgroup').write_text('0::/system.slice\n')
                with self.assertRaisesRegex(c.IsolationError, 'QEMU process is outside') as forbidden:
                    c.qemu_inventory()
                self.assertNotIsInstance(forbidden.exception, c.CensusChanged)
                (proc/'17/cgroup').unlink()
                with self.assertRaisesRegex(c.CensusChanged, 'process disappeared'):
                    c.qemu_inventory()
                (proc/'17/cgroup').write_text('0::/qemu.slice/100001.scope\n')
                (proc/'17/task/17/comm').unlink()
                with self.assertRaisesRegex(c.CensusChanged, 'thread disappeared'):
                    c.qemu_inventory()
                with patch.object(c.os, 'readlink', side_effect=PermissionError):
                    with self.assertRaises(PermissionError):
                        c.qemu_inventory()

    def test_scope_census_distinguishes_membership_change_from_stable_scan_mismatch(self):
        empty_proc = Mock()
        empty_proc.iterdir.return_value = []
        intervals = (({100001}, {17: 100001}), ({100001}, {17: 100001, 18: 100001}))
        with patch.object(c, 'Path', return_value=empty_proc), \
             patch.object(c, 'qemu_scope_census', side_effect=intervals):
            with self.assertRaisesRegex(c.CensusChanged, 'membership changed'):
                c.qemu_inventory()
        stable = ({100001}, {17: 100001})
        with patch.object(c, 'Path', return_value=empty_proc), \
             patch.object(c, 'qemu_scope_census', return_value=stable):
            with self.assertRaisesRegex(c.IsolationError, 'Stable native') as mismatch:
                c.qemu_inventory()
        self.assertNotIsInstance(mismatch.exception, c.CensusChanged)

    def test_missing_static_scope_control_and_permission_error_are_hard_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            scope = Path(folder) / 'qemu.slice/100001.scope'
            scope.mkdir(parents=True)
            with patch.object(c, 'CG', Path(folder)):
                with self.assertRaises(FileNotFoundError):
                    c.qemu_scope_census()
                with patch.object(c, 'read', side_effect=PermissionError):
                    with self.assertRaises(PermissionError):
                        c.qemu_scope_census()

    @contextmanager
    def boot_fixture(self, samples, *, apply_error=None):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            nonce = 'a' * 32
            previous = root / f'backups/pickle-cpu-isolation-{nonce}'
            previous.mkdir(parents=True)
            (previous / 'installation-complete.json').touch()
            (root / 'lib').mkdir()
            native_path = lambda value: root / Path(value).name if value in ('/var/backups', '/var/lib') else Path(value)
            def read(path, *, protected=False):
                return b'fixture' if protected else Path(path).read_bytes()
            with patch.multiple(c, Path=Mock(side_effect=native_path), read=Mock(side_effect=read),
                    approval=Mock(return_value={'nonce': nonce, 'authority_sha256': 'b' * 64}),
                    installed_custody=Mock(return_value=False), observe=Mock(side_effect=samples),
                    trusted_directory=Mock(), validate_observation=Mock(), verify=Mock(return_value={'verified': True}),
                    apply_parents=Mock(side_effect=apply_error)), patch.object(c.time, 'sleep') as pause:
                yield root / 'lib/pickle-cpu-isolation-boot-fixture-boot', pause

    def test_boot_retries_each_read_only_phase_around_one_apply(self):
        before = {'boot_id': 'fixture-boot', 'report': 'before'}
        after = {**before, 'report': 'after'}
        changed = c.CensusChanged('fixture instability')
        with self.boot_fixture([changed, changed, before, changed, changed, after]) as (attempt, pause):
            self.assertEqual(c.boot_apply(policy()), {'verified': True})
            self.assertEqual(c.observe.call_count, 6)
            self.assertEqual(pause.call_count, 4)
            c.apply_parents.assert_called_once()
            self.assertEqual((attempt / 'before.json').read_bytes(), c.canonical(before))
            self.assertEqual((attempt / 'after.json').read_bytes(), c.canonical(after))
            self.assertFalse((attempt / 'incomplete.json').exists())

    def test_boot_census_exhaustion_before_apply_writes_no_attempt(self):
        changed = c.CensusChanged('fixture instability')
        with self.boot_fixture([changed] * 3) as (attempt, pause):
            with self.assertRaises(c.CensusChanged):
                c.boot_apply(policy())
            self.assertEqual(c.observe.call_count, 3)
            self.assertEqual(pause.call_count, 2)
            c.apply_parents.assert_not_called()
            self.assertFalse(attempt.exists())

    def test_boot_post_apply_exhaustion_records_incomplete_and_fences_replay(self):
        before = {'boot_id': 'fixture-boot'}
        changed = c.CensusChanged('fixture instability')
        with self.boot_fixture([before, changed, changed, changed, before]) as (attempt, pause):
            with self.assertRaises(c.CensusChanged):
                c.boot_apply(policy())
            self.assertEqual(pause.call_count, 2)
            incomplete = (attempt / 'incomplete.json').read_bytes()
            self.assertEqual(json.loads(incomplete)['failure_reason'], 'census_unstable')
            self.assertFalse(json.loads(incomplete)['automatic_replay_permitted'])
            with self.assertRaises(FileExistsError):
                c.boot_apply(policy())
            c.apply_parents.assert_called_once()
            self.assertEqual((attempt / 'incomplete.json').read_bytes(), incomplete)
            self.assertFalse((attempt / 'complete.json').exists())

    def test_boot_does_not_retry_hard_observation_errors_or_failed_apply(self):
        before = {'boot_id': 'fixture-boot'}
        error = c.IsolationError('fixture hard failure')
        for samples, apply_error, applies in (([error], None, 0), ([before, error], None, 1),
                                             ([before], error, 1)):
            with self.subTest(samples=samples, apply_error=apply_error), \
                 self.boot_fixture(samples, apply_error=apply_error) as (attempt, pause):
                with self.assertRaisesRegex(c.IsolationError, 'hard failure'):
                    c.boot_apply(policy())
                self.assertEqual(c.observe.call_count, len(samples))
                self.assertEqual(c.apply_parents.call_count, applies)
                pause.assert_not_called()
                if applies:
                    incomplete = json.loads((attempt / 'incomplete.json').read_bytes())
                    self.assertEqual(incomplete['failure_reason'], 'precondition_failed')
                else:
                    self.assertFalse(attempt.exists())

    def test_completed_profile_survives_window_expiry_but_initial_boot_does_not(self):
        config=policy();program=b'closed fixture program'
        expected,_=c.render(config,topology(),program)
        now=datetime.now(timezone.utc)
        record={'schema_version':1,'node':config['node'],'policy_sha256':expected['policy_sha256'],
            'program_sha256':c.sha(program),'authority_sha256':'d'*64,
            'user_approval_ref':'fixture only; not an operator approval','user_approval_sha256':'e'*64,
            'window_start_utc':(now-timedelta(hours=2)).isoformat(),
            'window_end_utc':(now-timedelta(hours=1)).isoformat(),
            'persistent_boot_reapply':True,'nonce':'1'*32}
        installation=c.verify(config,observation(),authority_sha256='d'*64)
        installation['program_sha256']=c.sha(program)
        installation['observed_at_utc']=(now-timedelta(hours=1,minutes=30)).isoformat()
        activation=copy.deepcopy(installation)
        self.assertFalse(c.completed_phase(config,expected,record,program,installation,activation))
        with self.assertRaises(c.IsolationError):
            c.completed_phase(config,expected,record,program,installation,None)
        with self.assertRaises(c.IsolationError):
            c.completed_phase(config,expected,record,program,installation,None,allow_initial=True)
        with self.assertRaises(c.IsolationError):
            c.completed_phase(config,expected,record,program,None,None,allow_initial=True)
        activation['producer']='manual-claim'
        with self.assertRaises(c.IsolationError):
            c.completed_phase(config,expected,record,program,installation,activation)


if __name__=='__main__': unittest.main()
