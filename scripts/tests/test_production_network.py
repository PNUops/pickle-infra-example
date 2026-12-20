#!/usr/bin/env python3
"""Safety properties for owned network policy and lock failure handling."""
import copy
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS / "lib"))
import pve_guest_start as guest_start
from production_network import NetBirdMarkNotReady, firewall_plan, nft_filter_rule, nft_guard_text, parse_netbird_accept_mark, validate_config, validate_sdn_inventory

CONFIG = {
    "schema": 1, "cluster": "example-prod", "zone": "prodvx", "gateway_owner": "pve-a",
    "host_mtu": 1420, "guest_mtu": 1370, "uplink": "vmbr0", "mesh_interface": "wt0",
    "nodes": {"pve-a": {"campus": "192.0.2.30", "mesh": "100.64.0.30", "bmc_interface": "nic1", "bmc_address": "198.51.100.2"},
              "pve-b": {"campus": "192.0.2.31", "mesh": "100.64.0.31"}},
    "vnets": {"pinfra": {"vni": 927000, "cidr": "100.65.0.0/16", "gateway": "100.65.0.1"},
              "pguest": {"vni": 928000, "cidr": "100.66.0.0/16", "gateway": "100.66.0.1"}},
    "service_sources": {"api": "100.65.1.20", "proxy": "100.65.1.10", "sshgw": "100.65.1.30", "relay": "100.64.0.1"},
}
FILTER = '-A FORWARD -m mark --mark 0x1bd20 -j ACCEPT\n'
MANGLE = '-A NETBIRD-RT-PRE -i wt0 -m addrtype --dst-type LOCAL -j MARK --set-xmark 0x1bd20/0xffffffff\n'
PVE_SOURCE = 'my $FWACCEPTMARK_ON = "0x80000000/0x80000000";'


def load_script(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), SCRIPTS / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProductionNetworkTests(unittest.TestCase):
    def test_public_ssh_transit_is_an_exact_owner_only_dnat_and_forward(self):
        config = copy.deepcopy(CONFIG)
        config['public_ssh_transit'] = {
            'source': '192.0.2.10', 'destination': '100.65.1.30', 'port': 2224}
        validate_config(config)
        mark = (0x1bd20, 0xffffffff, 0x80000000)
        owner = firewall_plan(config, 'pve-a', mark, True)
        standby = firewall_plan(config, 'pve-b', mark, False)
        expected_standby = firewall_plan(CONFIG, 'pve-b', mark, False)
        expected_standby['iptables']['dnat'] = []
        expected_standby['iptables']['input'].append(
            ['-d', '192.0.2.31', '-p', 'tcp', '--dport', '2224', '-j', 'DROP'])
        self.assertEqual(standby, expected_standby)
        self.assertEqual(owner['iptables']['dnat'], [[
            '-i', 'vmbr0', '-s', '192.0.2.10', '-d', '192.0.2.30',
            '-p', 'tcp', '--dport', '2224', '-j', 'DNAT',
            '--to-destination', '100.65.1.30:2224']])
        expected = ['-i', 'vmbr0', '-o', 'pinfra', '-s', '192.0.2.10',
                    '-d', '100.65.1.30', '-p', 'tcp', '--dport', '2224',
                    '-m', 'conntrack', '--ctstate', 'NEW',
                    '--ctorigdst', '192.0.2.30', '--ctorigdstport', '2224', '-j', 'RETURN']
        self.assertIn(expected, owner['iptables']['forward'])
        self.assertIn(['-d', '192.0.2.30', '-p', 'tcp', '--dport', '2224', '-j', 'DROP'],
                      owner['iptables']['input'])
        guard = nft_guard_text(config, 'pve-a', mark, True, 'owned_guard')
        self.assertIn('ip saddr 192.0.2.10 ip daddr 100.65.1.30', guard)
        self.assertIn('ct original ip daddr 192.0.2.30', guard)
        self.assertIn('ct original proto-dst 2224 counter return', guard)
        standby_guard = nft_guard_text(config, 'pve-b', mark, False, 'owned_guard')
        self.assertIn('ip daddr 192.0.2.31 meta l4proto tcp tcp dport { 2224 } counter drop',
                      standby_guard)
        self.assertNotIn('ct original proto-dst 2224 counter return', standby_guard)

    def test_public_ssh_transit_rejects_broad_or_wrong_endpoints(self):
        valid = {'source': '192.0.2.10', 'destination': '100.65.1.30', 'port': 2224}
        changes = ({'source': '100.65.1.40'}, {'source': '192.0.2.30'},
                   {'source': '192.0.2.10/32'}, {'destination': '100.65.1.20'},
                   {'destination': '100.66.1.30'}, {'port': 22}, {'port': True},
                   {'port': 8006}, {'unknown': 'value'})
        for change in changes:
            config = copy.deepcopy(CONFIG)
            config['public_ssh_transit'] = {**valid, **change}
            with self.subTest(change=change), self.assertRaises((AssertionError, ValueError)):
                validate_config(config)

    def test_public_ssh_transit_coexists_with_existing_optional_routes(self):
        config = copy.deepcopy(CONFIG)
        config['interim_ingress'] = {'source': '192.0.2.11', 'destination': '100.65.1.10'}
        config['relay_transit'] = {'source': '100.64.0.1', 'api_destination': '100.65.1.20'}
        config['public_ssh_transit'] = {
            'source': '192.0.2.10', 'destination': '100.65.1.30', 'port': 2224}
        validate_config(config)
        mark = (0x1bd20, 0xffffffff, 0x80000000)
        owner = firewall_plan(config, 'pve-a', mark, True)
        self.assertEqual([row[row.index('--dport') + 1] for row in owner['iptables']['dnat']],
                         ['24080', '24443', '2224'])
        self.assertIn(['-i', 'vmbr0', '-o', 'pinfra', '-s', '100.64.0.1',
                       '-d', '100.65.1.20', '-p', 'tcp', '--dport', '8080',
                       '-m', 'conntrack', '--ctstate', 'NEW', '-j', 'RETURN'],
                      owner['iptables']['forward'])
        standby = firewall_plan(config, 'pve-b', mark, False)
        self.assertEqual(standby['iptables']['dnat'], [])
        self.assertIn(['-d', '192.0.2.31', '-p', 'tcp', '--dport', '2224', '-j', 'DROP'],
                      standby['iptables']['input'])
        self.assertFalse(any('2224' in row for row in standby['iptables']['forward']))

    def test_ssh_only_commit_validates_its_owned_dnat_on_owner_and_standby(self):
        module = load_script('production-network')
        config = copy.deepcopy(CONFIG)
        config['public_ssh_transit'] = {
            'source': '192.0.2.10', 'destination': '100.65.1.30', 'port': 2224}
        mark = (0x1bd20, 0xffffffff, 0x80000000)
        for node, active in (('pve-a', True), ('pve-b', False)):
            plan = firewall_plan(config, node, mark, active)

            def run(command, **_kwargs):
                if command[:4] == ['ip', '-j', '-4', 'address']:
                    vnet = command[-1]
                    addresses = [{'local': config['vnets'][vnet]['gateway']}] if active else []
                    return subprocess.CompletedProcess(command, 0, json.dumps([{'addr_info': addresses}]), '')
                binary, _table_flag, table, operation, chain = command[:5]
                for name, (candidate_table, hook) in module.HOOKS.items():
                    if candidate_table != table or name not in plan[binary]:
                        continue
                    if chain == hook:
                        output = f'-A {hook} -m comment --comment {module.COMMENT} -j {module.CHAINS[name]}\n'
                        return subprocess.CompletedProcess(command, 0, output, '')
                    if chain == module.CHAINS[name]:
                        output = ''.join(f'-A {chain} -j RETURN\n' for _ in range(len(plan[binary][name]) + 1))
                        return subprocess.CompletedProcess(command, 0, output, '')
                raise AssertionError(command)

            def sysctl(key):
                if key == 'net.ipv4.ip_forward':
                    return '1' if active else '0'
                return '0' if key.endswith('autoconf') or key == 'net.ipv6.conf.all.forwarding' else '1'

            with self.subTest(node=node), patch.object(module, 'cluster_check'), \
                 patch.object(module, 'mesh_profile', return_value={'mtu': 1420}), \
                 patch.object(module, 'check_links'), patch.object(module, 'guest_firewall_check'), \
                 patch.object(module, 'accept_mark', return_value=mark), \
                 patch.object(module, 'guard_fingerprints', return_value={}), \
                 patch.object(module.Path, 'read_text', return_value=json.dumps(
                     {'cluster': config['cluster'], 'zone': config['zone'], 'owner': 'pve-a'})), \
                 patch.object(module, 'sysctl', side_effect=sysctl), patch.object(module, 'run', side_effect=run), \
                 patch.object(module, 'assert_no_interim_dnat') as absent:
                module.validate_current(config, node, {'accept_mark': list(mark), 'guard_fingerprints': {}})
                absent.assert_not_called()

    def test_boot_readiness_waits_for_typed_absences_without_reconciling(self):
        module = load_script('production-network')
        now = [0.0]
        with patch.object(module, 'reconcile_readiness', side_effect=[
                module.ClusterMetadataNotReady('metadata'), module.MeshNotReady('mesh'),
                (False, (0x1bd20, 0xffffffff, 0x80000000))]) as readiness, \
             patch.object(module, 'reconcile') as reconcile, \
             patch.object(module.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(module.time, 'sleep', side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
            result = module.wait_for_startup_readiness(CONFIG, 'pve-a', {}, 5)
        self.assertEqual(result, {
            'attempts': 3,
            'elapsed_seconds': 2.0,
            'last_not_ready': 'mesh',
            'reason_counts': {'ClusterMetadataNotReady': 1, 'MeshNotReady': 1},
        })
        self.assertEqual(readiness.call_count, 3)
        reconcile.assert_not_called()

    def test_boot_readiness_times_out_each_typed_absence(self):
        module = load_script('production-network')
        for error in (module.ClusterMetadataNotReady('metadata'),
                      module.ClusterQuorumNotReady('quorum'), module.MeshNotReady('mesh'),
                      NetBirdMarkNotReady('marks'), module.GuestFirewallNotReady('firewall')):
            now = [0.0]
            with self.subTest(error=error), patch.object(module, 'reconcile_readiness', side_effect=error), \
                 patch.object(module.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(module.time, 'sleep', side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
                with self.assertRaisesRegex(RuntimeError, 'after 2 attempts in 2.000s'):
                    module.wait_for_startup_readiness(CONFIG, 'pve-a', {}, 2)

    def test_boot_readiness_rejects_fatal_layout_and_command_errors_immediately(self):
        module = load_script('production-network')
        for error in (AssertionError('unexpected cluster identity'),
                      AssertionError('unexpected VXLAN remote peer'),
                      RuntimeError('iptables failed')):
            with self.subTest(error=error), \
                 patch.object(module, 'reconcile_readiness', side_effect=error), \
                 patch.object(module.time, 'sleep') as sleep:
                with self.assertRaises(type(error)):
                    module.wait_for_startup_readiness(CONFIG, 'pve-a', {}, 120)
                sleep.assert_not_called()

    def test_boot_readiness_does_not_accept_completion_at_deadline(self):
        module = load_script('production-network')
        now = [0.0]

        def late_success(*_args):
            now[0] = 2.0
            return False, (0x1bd20, 0xffffffff, 0x80000000)

        with patch.object(module, 'reconcile_readiness', side_effect=late_success), \
             patch.object(module.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(module.time, 'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, 'after 1 attempts in 2.000s'):
                module.wait_for_startup_readiness(CONFIG, 'pve-a', {}, 2)
        sleep.assert_not_called()

    def test_reconcile_revalidates_before_any_mutation(self):
        module = load_script('production-network')
        with patch.object(module, 'reconcile_readiness',
                          side_effect=AssertionError('baseline changed')), \
             patch.object(module, 'install_chains') as install, \
             patch.object(module, 'sysctl') as sysctl:
            with self.assertRaisesRegex(AssertionError, 'baseline changed'):
                module.reconcile(CONFIG, 'pve-a', {})
        install.assert_not_called()
        sysctl.assert_not_called()

    def test_guest_firewall_absence_retries_only_after_explicit_legacy_enable(self):
        module = load_script('production-network')
        with patch.object(module, 'api', return_value=[{'id': 'qemu/100'}]), \
             patch.object(module.Path, 'read_text', return_value='[OPTIONS]\nenable: 1\n'), \
             patch.object(module, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')):
            with self.assertRaises(module.GuestFirewallNotReady):
                module.guest_firewall_check()
        with patch.object(module, 'api', return_value=[{'id': 'qemu/100'}]), \
             patch.object(module.Path, 'read_text', return_value='[OPTIONS]\nenable: 1\n'), \
             patch.object(module, 'run', side_effect=RuntimeError('iptables failed')):
            with self.assertRaisesRegex(RuntimeError, 'iptables failed'):
                module.guest_firewall_check()
        with patch.object(module, 'api', return_value=[{'id': 'qemu/100'}]), \
             patch.object(module.Path, 'read_text', return_value='[OPTIONS]\nenable: 0\n'), \
             patch.object(module, 'run') as run:
            with self.assertRaisesRegex(AssertionError, 'not enabled'):
                module.guest_firewall_check()
        run.assert_not_called()

    def test_cluster_wait_classifies_transient_metadata_and_quorum(self):
        module = load_script('production-network')
        rows = [{'type': 'cluster', 'name': CONFIG['cluster'], 'quorate': 0},
                *[{'type': 'node', 'name': name} for name in CONFIG['nodes']]]

        def cluster_api(status_rows, ha=None, options=None):
            def fake(path, *_args):
                if path == '/cluster/status':
                    return status_rows
                if path == '/cluster/ha/resources':
                    return [] if ha is None else ha
                return {} if options is None else options
            return fake

        with patch.object(module, 'api', side_effect=cluster_api(rows)):
            with self.assertRaises(module.ClusterQuorumNotReady):
                module.cluster_check(CONFIG)

        local_node_only = [{'type': 'node', 'name': 'pve-a', 'local': 1, 'online': 1}]
        with patch.object(module, 'api', side_effect=cluster_api(local_node_only)):
            with self.assertRaisesRegex(
                    module.ClusterMetadataNotReady,
                    r'cluster_rows=0.*observed_nodes=pve-a.*missing_nodes=pve-b'):
                module.cluster_check(CONFIG)

        partial_members = [rows[0], rows[1]]
        with patch.object(module, 'api', side_effect=cluster_api(partial_members)):
            with self.assertRaisesRegex(
                    module.ClusterMetadataNotReady,
                    r'cluster_rows=1.*cluster_name=example-prod.*missing_nodes=pve-b'):
                module.cluster_check(CONFIG)

        missing_name = [{'type': 'cluster', 'quorate': 0}, *copy.deepcopy(rows[1:])]
        with patch.object(module, 'api', side_effect=cluster_api(missing_name)):
            with self.assertRaisesRegex(
                    module.ClusterMetadataNotReady,
                    r'cluster_rows=1.*cluster_name=<absent>.*observed_node_count=2'):
                module.cluster_check(CONFIG)

        wrong = copy.deepcopy(rows[:-1])
        wrong[0]['name'] = 'other-cluster'
        with patch.object(module, 'api', side_effect=cluster_api(wrong)):
            with self.assertRaisesRegex(AssertionError, 'cluster identity'):
                module.cluster_check(CONFIG)

        missing_name_with_unknown_member = [
            {'type': 'cluster', 'quorate': 0},
            {'type': 'node', 'name': 'pve-a'},
            {'type': 'node', 'name': 'pve-c'},
        ]
        with patch.object(module, 'api', side_effect=cluster_api(missing_name_with_unknown_member)):
            with self.assertRaisesRegex(AssertionError, 'unknown cluster member'):
                module.cluster_check(CONFIG)

        for contradictory in (
                [rows[0], rows[1], copy.deepcopy(rows[1])],
                [rows[0], rows[1], {'type': 'node', 'name': 'pve-c'}],
                [rows[0], copy.deepcopy(rows[0]), *rows[1:]],
        ):
            with self.subTest(contradictory=contradictory), \
                 patch.object(module, 'api', side_effect=cluster_api(contradictory)):
                with self.assertRaises(AssertionError):
                    module.cluster_check(CONFIG)

        with patch.object(module, 'api', side_effect=cluster_api(rows, ha=[{'vmid': 100}])):
            with self.assertRaisesRegex(AssertionError, 'HA resources'):
                module.cluster_check(CONFIG)
        with patch.object(module, 'api', side_effect=cluster_api(
                local_node_only, ha=[{'vmid': 100}])):
            with self.assertRaisesRegex(AssertionError, 'HA resources'):
                module.cluster_check(CONFIG)
        with patch.object(module, 'api', side_effect=cluster_api(
                local_node_only, options={'nftables': True})):
            with self.assertRaisesRegex(AssertionError, 'nftables backend'):
                module.cluster_check(CONFIG)

        ready = copy.deepcopy(rows)
        ready[0]['quorate'] = 1
        with patch.object(module, 'api', side_effect=cluster_api(ready, options={})):
            module.cluster_check(CONFIG)
        for invalid in (None, True, '0', 1.0):
            with self.subTest(invalid=invalid), \
                 patch.object(module, 'api', side_effect=cluster_api(
                         ready, options={'nftables': invalid})):
                with self.assertRaisesRegex(AssertionError, 'nftables backend'):
                    module.cluster_check(CONFIG)

    def test_start_guests_is_guarded_and_never_uses_the_vendor_unit(self):
        module = load_script('production-network')
        state = {'phase': 'active', 'pending': False,
                 'guest_start_recovery': {'status': 'COMPLETED', 'boot_id': 'old-boot'}}
        calls = []
        timeouts = []
        def fake_run(argv, **kwargs):
            calls.append(argv)
            timeouts.append(kwargs.get('timeout'))
            stdout = ('ActiveState=inactive\nExecMainStartTimestampMonotonic=0\n'
                      if argv[:2] == ['systemctl', 'show'] else '')
            return subprocess.CompletedProcess(argv, 0, stdout, '')
        with patch.object(module, 'reconcile_readiness', side_effect=lambda *_: calls.append('ready')), \
             patch.object(module, 'validate_current', side_effect=lambda *_: calls.append('current')), \
             patch.object(module, 'local_checks', side_effect=lambda *_: calls.append('local')), \
             patch.object(module, 'run', side_effect=fake_run), \
             patch.object(module, 'write_json'), patch.object(module, 'current_boot_id', return_value='new-boot'), \
             patch.object(module.time, 'time', side_effect=[10, 11]):
            module.start_guests(CONFIG, 'pve-a', state)
        self.assertEqual(calls[:3], ['ready', 'current', 'local'])
        self.assertEqual(calls[3:], [
            ['/usr/share/pve-manager/helpers/pve-startall-delay'],
            'ready', 'current', 'local',
            ['systemctl', 'show', 'pve-guests.service', '-p', 'ActiveState',
             '-p', 'ExecMainStartTimestampMonotonic'],
            ('/usr/bin/pvesh', '--nooutput', 'create', '/nodes/localhost/startall',
             '--max-workers', '1')])
        self.assertFalse(any(isinstance(call, list) and 'start' in call for call in calls))
        self.assertEqual([timeout for timeout in timeouts if timeout is not None],
                         [module.GUEST_START_DELAY_TIMEOUT, module.GUEST_STARTALL_TIMEOUT])
        self.assertEqual(state['guest_start_recovery']['status'], 'COMPLETED')
        self.assertEqual(state['guest_start_recovery']['boot_id'], 'new-boot')

    def test_native_start_failure_is_visible_when_bulk_command_exits_zero(self):
        module = load_script('production-network')
        worker = subprocess.CompletedProcess([], 0, '',
            'Starting CT 202\nStarting CT 202 failed: cpu isolation precondition\n'
            'Starting VM 100001\nStarting VM 100002\n')
        inventory = [
            subprocess.CompletedProcess([], 0, '[{"vmid":100001,"status":"running"}]', ''),
            subprocess.CompletedProcess([], 0, '[{"vmid":202,"status":"running"}]', ''),
        ]
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(guest_start, 'RESULT', Path(tmp) / 'result.json'), \
             patch.object(guest_start.subprocess, 'run', return_value=worker) as run, \
             patch.object(guest_start, 'run_cli', side_effect=inventory), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            guest_start.boot()
            run.assert_called_once_with(module.START_COMMAND, capture_output=True, text=True)
            self.assertEqual(guest_start.check(), 1)
            self.assertEqual(json.loads(guest_start.RESULT.read_text()), {
                'command_ok': True, 'verified': True, 'failed_vmids': [202, 100002]})

    def test_native_start_warning_without_guest_id_is_not_reported_as_healthy(self):
        with patch.object(guest_start, 'run_cli') as run:
            output = subprocess.CompletedProcess([], 0, 'could not determine running state\n', '')
            with self.assertRaisesRegex(RuntimeError, 'unexpected Proxmox startup output'):
                guest_start.stopped_guests(output, run)
            output = subprocess.CompletedProcess([], 0, '',
                "waiting for quorum ...\ngot quorum\nremoved left over backup lock from '100001'!\nTASK OK\n")
            self.assertEqual(guest_start.stopped_guests(output, run), [])
            output = subprocess.CompletedProcess([], 0, '', '')
            self.assertEqual(guest_start.stopped_guests(output, run), [])
            run.assert_not_called()

    def test_start_guests_refuses_uncommitted_or_failed_validation(self):
        module = load_script('production-network')
        for state, failure in (({'phase': 'active', 'pending': True}, None),
                               ({'phase': 'active', 'pending': False}, AssertionError('invalid'))):
            with self.subTest(state=state), \
                 patch.object(module, 'reconcile_readiness', side_effect=failure), \
                 patch.object(module, 'current_boot_id', return_value='boot'), \
                 patch.object(module, 'run') as run:
                with self.assertRaises(AssertionError):
                    module.start_guests(CONFIG, 'pve-a', state)
                run.assert_not_called()

        with patch.object(module, 'reconcile_readiness'), \
             patch.object(module, 'validate_current'), patch.object(module, 'local_checks'), \
             patch.object(module, 'current_boot_id', return_value='boot'), \
             patch.object(module, 'run', return_value=subprocess.CompletedProcess(
                     [], 0, 'ActiveState=active\nExecMainStartTimestampMonotonic=42\n', '')) as run:
            with self.assertRaisesRegex(AssertionError, 'was not skipped'):
                module.start_guests(CONFIG, 'pve-a', {'phase': 'active', 'pending': False})
        self.assertEqual(run.call_count, 2)

        for previous in ({'status': 'COMPLETED', 'boot_id': 'boot'},
                         {'status': 'STARTING', 'boot_id': 'older'},
                         {'status': 'UNKNOWN', 'boot_id': 'older'},
                         {'status': 'COMPLETED'}):
            state = {'phase': 'active', 'pending': False, 'guest_start_recovery': previous}
            with self.subTest(previous=previous), \
                 patch.object(module, 'current_boot_id', return_value='boot'), \
                 patch.object(module, 'run') as run:
                with self.assertRaises(AssertionError):
                    module.start_guests(CONFIG, 'pve-a', state)
                run.assert_not_called()

    def test_start_guests_revalidates_after_delay_before_starting(self):
        module = load_script('production-network')
        state = {'phase': 'active', 'pending': False}
        with patch.object(module, 'current_boot_id', return_value='boot'), \
             patch.object(module, 'reconcile_readiness', side_effect=[None, AssertionError('stale')]), \
             patch.object(module, 'validate_current'), patch.object(module, 'local_checks'), \
             patch.object(module, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run, \
             patch.object(module, 'write_json') as write:
            with self.assertRaisesRegex(AssertionError, 'stale'):
                module.start_guests(CONFIG, 'pve-a', state)
        self.assertEqual(run.call_args_list, [
            call(['/usr/share/pve-manager/helpers/pve-startall-delay'],
                 timeout=module.GUEST_START_DELAY_TIMEOUT)])
        write.assert_not_called()
        self.assertNotIn('guest_start_recovery', state)

    def test_start_guests_records_unknown_outcome_and_blocks_retry(self):
        module = load_script('production-network')
        state = {'phase': 'active', 'pending': False}
        results = [
            subprocess.CompletedProcess([], 0, '', ''),
            subprocess.CompletedProcess([], 0,
                'ActiveState=inactive\nExecMainStartTimestampMonotonic=0\n', ''),
            subprocess.TimeoutExpired('pvesh', module.GUEST_STARTALL_TIMEOUT),
        ]
        with patch.object(module, 'reconcile_readiness'), patch.object(module, 'validate_current'), \
             patch.object(module, 'local_checks'), patch.object(module, 'run', side_effect=results), \
             patch.object(module, 'current_boot_id', return_value='boot'), \
             patch.object(module, 'write_json') as write, \
             patch.object(module.time, 'time', side_effect=[10, 11]):
            with self.assertRaisesRegex(RuntimeError, 'outcome is unknown'):
                module.start_guests(CONFIG, 'pve-a', state)
        self.assertEqual(state['guest_start_recovery']['status'], 'UNKNOWN')
        self.assertEqual(write.call_count, 2)
        with patch.object(module, 'run') as run:
            with patch.object(module, 'current_boot_id', return_value='other-boot'), \
                 self.assertRaisesRegex(AssertionError, 'needs operator investigation'):
                module.start_guests(CONFIG, 'pve-a', state)
        run.assert_not_called()

    def test_boot_unit_holds_guest_dependency_with_bounded_headroom(self):
        module = load_script('production-network')
        text = (SCRIPTS / 'production-network.py').read_text()
        self.assertIn('Before=pve-guests.service', text)
        self.assertIn('Requires=' + module.UNIT, text)
        self.assertIn('After=' + module.UNIT, text)
        self.assertIn('TimeoutStartSec=180s', text)
        self.assertIn('--startup-wait-seconds 120 --apply', text)
        self.assertNotIn('Upholds=', text)
        self.assertNotIn('systemctl", "start", "pve-guests', text)

    def test_startup_wait_is_boot_reconcile_only_and_defaults_to_immediate(self):
        module = load_script('production-network')
        module.validate_startup_wait('reconcile', 0, False, False)
        module.validate_startup_wait('reconcile', 120, True, True)
        for values in (('activate', 120, True, True), ('reconcile', 121, True, True),
                       ('reconcile', 120, False, True), ('reconcile', 120, True, False),
                       ('reconcile', -1, True, True)):
            with self.subTest(values=values), self.assertRaises(AssertionError):
                module.validate_startup_wait(*values)

    def test_mark_parser_distinguishes_only_transient_empty_rules(self):
        with self.assertRaises(NetBirdMarkNotReady):
            parse_netbird_accept_mark('', MANGLE, PVE_SOURCE)
        with self.assertRaises(NetBirdMarkNotReady):
            parse_netbird_accept_mark(FILTER, '', PVE_SOURCE)
        with self.assertRaises(AssertionError):
            parse_netbird_accept_mark(FILTER + FILTER, MANGLE, PVE_SOURCE)
        with self.assertRaisesRegex(AssertionError, 'ambiguous global accept mark'):
            parse_netbird_accept_mark(FILTER + FILTER.replace('0x1bd20', '0x42'), '', PVE_SOURCE)
        with self.assertRaisesRegex(AssertionError, 'setter/mask'):
            parse_netbird_accept_mark(FILTER.replace('0x1bd20', '0x1bd20/0xffff'), '', PVE_SOURCE)
        with self.assertRaisesRegex(AssertionError, 'unknown NetBird ingress'):
            parse_netbird_accept_mark(FILTER, MANGLE.replace('-i wt0', '-i wt1'), PVE_SOURCE)
        with self.assertRaisesRegex(AssertionError, 'unknown NetBird ingress'):
            parse_netbird_accept_mark('', MANGLE.replace('-i wt0', '-i wt1'), PVE_SOURCE)
        with self.assertRaisesRegex(AssertionError, 'not permitted'):
            parse_netbird_accept_mark('', MANGLE.replace('LOCAL', 'UNICAST'), PVE_SOURCE)
        with self.assertRaisesRegex(AssertionError, 'setter/mask'):
            parse_netbird_accept_mark('', MANGLE.replace('0xffffffff', '0xffff'), PVE_SOURCE)

    def test_mark_readiness_retries_empty_rules_until_two_strict_successes(self):
        module = load_script('production-network')
        expected = (0x1bd20, 0xffffffff, 0x80000000)
        now = [0.0]
        state = {}
        with patch.object(module, 'accept_mark', side_effect=[
                NetBirdMarkNotReady('not ready'), expected, expected]), \
             patch.object(module.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(module.time, 'sleep', side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)), \
             patch.object(module, 'write_json'):
            self.assertEqual(module.wait_for_accept_mark(expected, state), expected)
        self.assertEqual(state['accept_mark_readiness']['attempts'], 3)
        self.assertEqual(state['accept_mark_readiness']['consecutive_successes'], 2)
        self.assertTrue(state['accept_mark_readiness']['ready'])
        self.assertEqual(state['accept_mark_readiness']['elapsed_seconds'], 0.5)

    def test_mark_readiness_times_out_without_real_sleep(self):
        module = load_script('production-network')
        now = [0.0]
        state = {}
        with patch.object(module, 'MARK_READY_TIMEOUT', 0.5), \
             patch.object(module, 'accept_mark', side_effect=NetBirdMarkNotReady('not ready')), \
             patch.object(module.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(module.time, 'sleep', side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)), \
             patch.object(module, 'write_json'):
            with self.assertRaisesRegex(RuntimeError, 'after 2 attempts in 0.500s'):
                module.wait_for_accept_mark((0x1bd20, 0xffffffff, 0x80000000), state)
        self.assertEqual(state['accept_mark_readiness']['attempts'], 2)
        self.assertFalse(state['accept_mark_readiness']['ready'])

    def test_mark_readiness_rejects_changed_layout_and_command_errors_immediately(self):
        module = load_script('production-network')
        expected = (0x1bd20, 0xffffffff, 0x80000000)
        for failure in ((0x1bd20, 0xffff, 0x80000000), RuntimeError('iptables failed')):
            effect = failure if isinstance(failure, Exception) else None
            with self.subTest(failure=failure), \
                 patch.object(module, 'accept_mark', side_effect=effect, return_value=failure), \
                 patch.object(module.time, 'sleep') as sleep, patch.object(module, 'write_json'):
                with self.assertRaises((AssertionError, RuntimeError)):
                    module.wait_for_accept_mark(expected, {})
                sleep.assert_not_called()

    def test_mark_readiness_does_not_accept_success_at_the_deadline(self):
        module = load_script('production-network')
        expected = (0x1bd20, 0xffffffff, 0x80000000)
        now = [0.0]

        def late_success():
            now[0] = 0.5
            return expected

        with patch.object(module, 'MARK_READY_TIMEOUT', 0.5), \
             patch.object(module, 'accept_mark', side_effect=late_success), \
             patch.object(module.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(module.time, 'sleep') as sleep, patch.object(module, 'write_json'):
            with self.assertRaisesRegex(RuntimeError, 'after 1 attempts in 0.500s'):
                module.wait_for_accept_mark(expected, {})
        sleep.assert_not_called()

    def test_runtime_rollback_removes_every_installed_entry_point_and_library(self):
        module = load_script('production-network')
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / 'runtime'
            config = Path(tmp) / 'settings.json'
            with patch.object(module, 'RUNTIME', runtime), patch.object(module, 'CONFIG', config):
                module.install_runtime(CONFIG)
                self.assertTrue((runtime / 'lib/pve_guest_start.py').is_file())
                module.remove_runtime()
            self.assertFalse(runtime.exists())

    def test_successful_rollback_disarms_only_its_timer_after_verification(self):
        module = load_script('production-network')
        calls = []
        with patch.object(module, 'local_checks', side_effect=lambda *_: calls.append('checked')), \
             patch.object(module, 'stop_transient_unit', side_effect=lambda unit: calls.append(unit)):
            module.finish_successful_rollback(CONFIG, 'pve-a', {})
        self.assertEqual(calls, ['checked', module.TIMER + '.timer'])

    def test_failed_rollback_verification_preserves_the_timer(self):
        module = load_script('production-network')
        with patch.object(module, 'local_checks', side_effect=AssertionError('verification failed')), \
             patch.object(module, 'stop_transient_unit') as stop:
            with self.assertRaisesRegex(AssertionError, 'verification failed'):
                module.finish_successful_rollback(CONFIG, 'pve-a', {})
        stop.assert_not_called()

    def test_transient_selfcheck_cleanup_accepts_units_collected_after_success(self):
        module = load_script('production-network')
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[1] == 'stop':
                return subprocess.CompletedProcess(argv, 5, '', f'Unit {argv[2]} not loaded.')
            return subprocess.CompletedProcess(argv, 0, 'not-found\n', '')

        with patch.object(module, 'run', side_effect=fake_run):
            module.stop_transient_unit('example-selfcheck.timer')
            module.stop_transient_unit('example-selfcheck.service')
        self.assertEqual([call[0][2] for call in calls if call[0][1] == 'stop'],
                         ['example-selfcheck.timer', 'example-selfcheck.service'])

    def test_transient_selfcheck_cleanup_stops_loaded_units_without_state_probe(self):
        module = load_script('production-network')
        with patch.object(module, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            module.stop_transient_unit('example-selfcheck.timer')
        run.assert_called_once_with(['systemctl', 'stop', 'example-selfcheck.timer'], check=False)

    def test_transient_selfcheck_cleanup_does_not_hide_stop_errors_or_loaded_units(self):
        module = load_script('production-network')
        failures = [
            [subprocess.CompletedProcess([], 1, '', 'Access denied'),
             subprocess.CompletedProcess([], 0, 'not-found\n', '')],
            [subprocess.CompletedProcess([], 5, '', 'stop failed'),
             subprocess.CompletedProcess([], 0, 'loaded\n', '')],
        ]
        for results in failures:
            with self.subTest(results=results), patch.object(module, 'run', side_effect=results):
                with self.assertRaisesRegex(RuntimeError, 'systemctl stop'):
                    module.stop_transient_unit('example-selfcheck.timer')

    def test_transient_selfcheck_cleanup_does_not_hide_state_query_failure(self):
        module = load_script('production-network')
        with patch.object(module, 'run', side_effect=[
                subprocess.CompletedProcess([], 5, '', 'Unit not loaded'),
                RuntimeError('systemctl show failed')]):
            with self.assertRaisesRegex(RuntimeError, 'systemctl show failed'):
                module.stop_transient_unit('example-selfcheck.service')

    def test_commit_refuses_disabled_bridge_filtering_without_writing(self):
        module = load_script('production-network')
        for disabled in ('net.bridge.bridge-nf-call-iptables', 'net.bridge.bridge-nf-call-ip6tables'):
            with patch.object(module, 'cluster_check'), patch.object(module, 'mesh_profile', return_value={'mtu': 1420}), \
                 patch.object(module, 'check_links'), patch.object(module, 'guest_firewall_check'), \
                 patch.object(module, 'sysctl', side_effect=lambda key: '0' if key == disabled else '1') as sysctl, \
                 patch.object(module, 'install_chains') as install:
                with self.assertRaisesRegex(AssertionError, 'bridged guest filtering'):
                    module.validate_current(CONFIG, 'pve-a', {})
                install.assert_not_called()
                self.assertTrue(all(len(call.args) == 1 for call in sysctl.call_args_list))

    def test_initial_routes_reject_overlap_even_when_not_on_main_table(self):
        module = load_script('production-network')
        result = subprocess.CompletedProcess([], 0, json.dumps([{'dst': '100.66.9.0/24', 'table': 100}]), '')
        with patch.object(module, 'run', return_value=result):
            with self.assertRaisesRegex(AssertionError, 'existing route overlaps'):
                module.check_initial_routes(CONFIG)

    def test_controller_ssh_does_not_reuse_a_management_connection(self):
        module = load_script('verify-production-network')
        with patch.object(module, 'run', return_value='pve-a') as run:
            module.ssh('pve-a', ['hostname', '-s'], mesh='100.64.0.30', campus='192.0.2.30')
        command = run.call_args.args[0]
        for option in ('ControlPath=none', 'ProxyJump=none', 'ProxyCommand=none', 'Hostname=100.64.0.30', 'HostKeyAlias=192.0.2.30'):
            self.assertIn(option, command)

    def test_optimized_python_cannot_disable_safety_checks(self):
        code = f'import sys;sys.path.insert(0,{str(SCRIPTS / "lib")!r});import production_network'
        result = subprocess.run([sys.executable, '-B', '-O', '-c', code], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('safety checks require normal Python mode', result.stderr)

    def test_known_marks_are_accepted_but_ambiguous_or_partial_masks_are_refused(self):
        self.assertEqual(parse_netbird_accept_mark(FILTER, MANGLE, PVE_SOURCE), (0x1bd20, 0xffffffff, 0x80000000))
        for malformed in (FILTER + '-A FORWARD -m mark --mark 0x42 -j ACCEPT\n',
                          FILTER.replace('0x1bd20', '0x1bd20/0xffff')):
            with self.assertRaises(AssertionError):
                parse_netbird_accept_mark(malformed, MANGLE, PVE_SOURCE)
        with self.assertRaises(AssertionError):
            parse_netbird_accept_mark(FILTER, '', PVE_SOURCE)

    def test_mark_cleanup_never_matches_or_clears_pve_bits(self):
        plan = firewall_plan(CONFIG, 'pve-a', (0x1bd20, 0xffffffff, 0x80000000), True)
        for rules in plan.values():
            for rule in rules['mangle']:
                self.assertIn(rule[rule.index('--physdev-in') + 1], ('vxlan_pinfra', 'vxlan_pguest'))
                value, mask = (int(part, 0) for part in rule[rule.index('--mark') + 1].split('/'))
                clear = int(rule[rule.index('--set-xmark') + 1].split('/')[1], 0)
                self.assertEqual(mask, 0xffffffff)
                self.assertEqual(value & clear, value)
                self.assertEqual(clear & 0x80000000, 0)
                self.assertNotEqual((value | 0x80000000) & mask, value)

    def test_bridge_and_mark_conflicts_fail_before_building_a_plan(self):
        config = copy.deepcopy(CONFIG)
        config['vnets']['pguest']['cidr'] = config['vnets']['pinfra']['cidr']
        with self.assertRaises(AssertionError):
            validate_config(config)
        with self.assertRaises(AssertionError):
            parse_netbird_accept_mark(FILTER.replace('0x1bd20', '0x8001bd20'),
                                      MANGLE.replace('0x1bd20', '0x8001bd20'), PVE_SOURCE)

    def test_unrelated_zone_and_modified_owned_vnet_are_never_adopted(self):
        with self.assertRaises(AssertionError):
            validate_sdn_inventory(CONFIG, [{'zone': 'someoneelse'}], [])
        with self.assertRaises(AssertionError):
            validate_sdn_inventory(CONFIG, [], [{'vnet': 'pguest', 'zone': 'prodvx', 'tag': 3}])

    def test_standby_has_no_nat_and_no_routed_guest_egress(self):
        plan = firewall_plan(CONFIG, 'pve-b', (0x1bd20, 0xffffffff, 0x80000000), False)
        self.assertEqual(plan['iptables']['nat'], [])
        self.assertNotIn(['-i', 'pguest', '-o', 'vmbr0', '-j', 'RETURN'], plan['iptables']['forward'])
        self.assertIn(['-i', 'pguest', '-o', 'pguest', '-j', 'RETURN'], plan['iptables']['forward'])

    def test_interim_ingress_active_standby_and_original_tuple(self):
        config = copy.deepcopy(CONFIG)
        config['interim_ingress'] = {'source': '192.0.2.10', 'destination': '100.65.1.10'}
        validate_config(config)
        mark = (0x1bd20, 0xffffffff, 0x80000000)
        active = firewall_plan(config, 'pve-a', mark, True)
        standby = firewall_plan(config, 'pve-b', mark, False)
        self.assertEqual(len(active['iptables']['dnat']), 2)
        self.assertEqual(standby['iptables']['dnat'], [])
        self.assertNotIn('dnat', active['ip6tables'])
        self.assertNotIn('dnat', standby['ip6tables'])
        for port in ('24080', '24443'):
            self.assertIn(['-i', 'vmbr0', '-s', '192.0.2.10', '-d', '192.0.2.30',
                           '-p', 'tcp', '--dport', port, '-j', 'DNAT',
                           '--to-destination', '100.65.1.10:' + port], active['iptables']['dnat'])
            forward = ['-i', 'vmbr0', '-o', 'pinfra', '-s', '192.0.2.10', '-d', '100.65.1.10',
                       '-p', 'tcp', '--dport', port, '-m', 'conntrack', '--ctstate', 'NEW',
                       '--ctorigdst', '192.0.2.30', '--ctorigdstport', port, '-j', 'RETURN']
            self.assertIn(forward, active['iptables']['forward'])
            self.assertNotIn(forward, standby['iptables']['forward'])
            self.assertIn('ct original ip daddr 192.0.2.30', nft_filter_rule(forward, 'ipv4'))
            self.assertIn('ct original proto-dst ' + port, nft_guard_text(config, 'pve-a', mark, True, 'guard'))
            self.assertIn(['-d', '192.0.2.31', '-p', 'tcp', '--dport', port,
                           '-j', 'DROP'], standby['iptables']['input'])
        self.assertNotIn('dnat', firewall_plan(CONFIG, 'pve-a', mark, True)['iptables'])

    def test_interim_ingress_rejects_unowned_endpoints_and_shape(self):
        for ingress in (None, {}, {'source': '192.0.2.10', 'destination': '100.65.1.10', 'port': 80},
                        {'source': '100.66.1.10', 'destination': '100.65.1.10'},
                        {'source': '192.0.2.30', 'destination': '100.65.1.10'},
                        {'source': '100.64.0.30', 'destination': '100.65.1.10'},
                        {'source': '198.51.100.2', 'destination': '100.65.1.10'},
                        {'source': '192.0.2.10', 'destination': '100.65.0.1'},
                        {'source': '192.0.2.10', 'destination': '100.65.1.20'},
                        {'source': '100.65.1.10', 'destination': '100.65.1.10'},
                        {'source': True, 'destination': '100.65.1.10'},
                        {'source': 3221225994, 'destination': '100.65.1.10'},
                        {'source': '192.0.2.10 ', 'destination': '100.65.1.10'},
                        {'source': '192.0.2.10', 'destination': True},
                        {'source': '192.0.2.10', 'destination': 1681981706},
                        {'source': '192.0.2.10', 'destination': '100.65.1.10 '}):
            with self.subTest(ingress=ingress):
                config = copy.deepcopy(CONFIG)
                config['interim_ingress'] = ingress
                with self.assertRaises((AssertionError, ValueError, KeyError)):
                    validate_config(config)

    def test_absent_relay_transit_keeps_existing_plan_and_guard_bytes(self):
        import hashlib
        mark = (0x1bd20, 0xffffffff, 0x80000000)
        expected = {
            ('pve-a', True): ('455cb04b488c45fa8b1117a53c9306c0a81bd655a3175a1ea16baa314029c437',
                              'dc11a6322e96bb2675c63c22627a6f2de34d713acd078844b7db8d77b6904f5c'),
            ('pve-b', False): ('69b6f850f2443818202db6c0eda407c8afcfaa5f306cfdb55e2d52e8ee70b3c3',
                               '873b7c141c64c545e654f5fcd9e041de0e53047bbdc16e3ebedbef51099da108'),
        }
        for (node, active), (plan_hash, guard_hash) in expected.items():
            with self.subTest(node=node):
                plan = firewall_plan(CONFIG, node, mark, active)
                raw = json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), plan_hash)
                guard = nft_guard_text(CONFIG, node, mark, active, 'owned_guard').encode()
                self.assertEqual(hashlib.sha256(guard).hexdigest(), guard_hash)

    def test_relay_transit_is_owner_only_and_returns_to_guest_firewall(self):
        config = copy.deepcopy(CONFIG)
        config['relay_transit'] = {'source': '100.64.0.1', 'api_destination': '100.65.1.20'}
        validate_config(config)
        mark = (0x1bd20, 0xffffffff, 0x80000000)
        owner = firewall_plan(config, 'pve-a', mark, True)
        standby = firewall_plan(config, 'pve-b', mark, False)
        base = firewall_plan(CONFIG, 'pve-a', mark, True)
        self.assertEqual(standby, firewall_plan(CONFIG, 'pve-b', mark, False))
        self.assertEqual(owner['ip6tables'], base['ip6tables'])
        self.assertEqual(owner['iptables']['nat'], base['iptables']['nat'])
        self.assertEqual(owner['iptables']['dnat'] if 'dnat' in owner['iptables'] else None,
                         base['iptables']['dnat'] if 'dnat' in base['iptables'] else None)
        added = [rule for rule in owner['iptables']['forward'] if
                 rule[:6] == ['-i', 'vmbr0', '-o', 'pguest', '-s', '100.64.0.1'] or
                 rule[:6] == ['-i', 'vmbr0', '-o', 'pinfra', '-s', '100.64.0.1']]
        self.assertEqual(len(added), 5)
        for protocol in ('tcp', 'udp'):
            deny = ['-i', 'vmbr0', '-o', 'pguest', '-s', '100.64.0.1', '-d', '100.66.0.0/16',
                    '-p', protocol, '--dport', '22', '-j', 'DROP']
            grant = ['-i', 'vmbr0', '-o', 'pguest', '-s', '100.64.0.1', '-d', '100.66.0.0/16',
                     '-p', protocol, '-m', 'conntrack', '--ctstate', 'NEW', '-j', 'RETURN']
            self.assertLess(owner['iptables']['forward'].index(deny),
                            owner['iptables']['forward'].index(grant))
            established = ['-i', 'vmbr0', '-o', 'pguest', '-m', 'conntrack',
                           '--ctstate', 'ESTABLISHED,RELATED', '-j', 'RETURN']
            self.assertLess(owner['iptables']['forward'].index(deny),
                            owner['iptables']['forward'].index(established))
        api = ['-i', 'vmbr0', '-o', 'pinfra', '-s', '100.64.0.1', '-d', '100.65.1.20',
               '-p', 'tcp', '--dport', '8080', '-m', 'conntrack', '--ctstate', 'NEW', '-j', 'RETURN']
        self.assertIn(api, owner['iptables']['forward'])
        self.assertFalse(any(rule[-1] == 'ACCEPT' for rule in owner['iptables']['forward']))
        text = nft_guard_text(config, 'pve-a', mark, True, 'owned_guard')
        for rule in added:
            self.assertIn(nft_filter_rule(rule, 'ipv4'), text)
        self.assertIn('counter return', text)
        self.assertNotIn('counter accept', text)
        self.assertEqual(nft_guard_text(config, 'pve-b', mark, False, 'owned_guard'),
                         nft_guard_text(CONFIG, 'pve-b', mark, False, 'owned_guard'))

    def test_relay_transit_rejects_malformed_and_wrong_boundary(self):
        candidates = [None, {}, {'source': '100.64.0.1'},
                      {'source': '100.64.0.1', 'api_destination': '100.65.1.20', 'port': 8080},
                      {'source': True, 'api_destination': '100.65.1.20'},
                      {'source': 123, 'api_destination': '100.65.1.20'},
                      {'source': '100.64.0.2', 'api_destination': '100.65.1.20'},
                      {'source': '100.64.0.1 ', 'api_destination': '100.65.1.20'},
                      {'source': '100.64.0.1', 'api_destination': True},
                      {'source': '100.64.0.1', 'api_destination': '100.65.1.21'},
                      {'source': '100.64.0.1', 'api_destination': '100.65.0.1'}]
        for candidate in candidates:
            with self.subTest(candidate=candidate):
                config = copy.deepcopy(CONFIG)
                config['relay_transit'] = candidate
                with self.assertRaises((AssertionError, ValueError, KeyError, TypeError)):
                    validate_config(config)
        for source in ('100.65.1.21', '100.66.1.21', '192.0.2.30', '100.64.0.30',
                       '127.0.0.1', '198.51.100.2', '100.64.0.31', '0.0.0.0', '255.255.255.255'):
            with self.subTest(source=source):
                config = copy.deepcopy(CONFIG)
                config['service_sources']['relay'] = source
                config['relay_transit'] = {'source': source, 'api_destination': '100.65.1.20'}
                with self.assertRaises((AssertionError, ValueError)):
                    validate_config(config)

    def test_interim_dnat_hook_lifecycle_is_ipv4_only(self):
        module = load_script('production-network')
        config = copy.deepcopy(CONFIG)
        config['interim_ingress'] = {'source': '192.0.2.10', 'destination': '100.65.1.10'}
        plan = firewall_plan(config, 'pve-a', (0x1bd20, 0xffffffff, 0x80000000), True)
        with patch.object(module, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            module.install_chains(plan)
        ipv4_batches = [item.kwargs['stdin'] for item in run.call_args_list
                        if item.args and item.args[0] == ['iptables-restore', '--noflush', '--wait', '10']]
        ipv6_batches = [item.kwargs['stdin'] for item in run.call_args_list
                        if item.args and item.args[0] == ['ip6tables-restore', '--noflush', '--wait', '10']]
        nat_batch = next(batch for batch in ipv4_batches if batch.startswith('*nat\n'))
        self.assertIn('-I PREROUTING 1 -m comment --comment example-production-network -j PKL-PROD-DNAT', nat_batch)
        self.assertFalse(any('PKL-PROD-DNAT' in batch for batch in ipv6_batches))
        with patch.object(module, 'run', return_value=subprocess.CompletedProcess([], 1, '', '')) as run:
            module.clear_chains()
        self.assertFalse(any(item.args and item.args[0][:1] == ['ip6tables'] and
                             'PKL-PROD-DNAT' in item.args[0] for item in run.call_args_list))

    def test_absent_interim_config_rejects_residual_owned_dnat(self):
        module = load_script('production-network')
        clean = subprocess.CompletedProcess([], 1, '', '')
        with patch.object(module, 'run', side_effect=[
                subprocess.CompletedProcess([], 0, '', ''), clean]):
            module.assert_no_interim_dnat()
        with patch.object(module, 'run', return_value=subprocess.CompletedProcess(
                [], 0, '-A PREROUTING -m comment --comment example-production-network -j PKL-PROD-DNAT\n', '')):
            with self.assertRaisesRegex(AssertionError, 'DNAT hook'):
                module.assert_no_interim_dnat()
        with patch.object(module, 'run', side_effect=[
                subprocess.CompletedProcess([], 0, '', ''),
                subprocess.CompletedProcess([], 0, '-N PKL-PROD-DNAT\n', '')]):
            with self.assertRaisesRegex(AssertionError, 'DNAT chain'):
                module.assert_no_interim_dnat()
        with patch.object(module, 'run', side_effect=[
                subprocess.CompletedProcess([], 0,
                    '-A PREROUTING -p tcp --dport 24443 -j DNAT --to-destination 100.65.1.10:24443\n', ''), clean]):
            module.assert_no_interim_dnat()

    def test_active_owner_allows_only_configured_pbs_backup_tuple(self):
        config = copy.deepcopy(CONFIG)
        config['backup_service'] = {'source': '100.65.1.21', 'destination': '203.0.113.40', 'port': 8007}
        validate_config(config)
        plan = firewall_plan(config, 'pve-a', (0x1bd20, 0xffffffff, 0x80000000), True)
        forward = plan['iptables']['forward']
        nat = plan['iptables']['nat']
        self.assertIn(['-i', 'pinfra', '-o', 'wt0', '-s', '100.65.1.21', '-d', '203.0.113.40',
                       '-p', 'tcp', '--dport', '8007', '-j', 'RETURN'], forward)
        self.assertIn(['-i', 'wt0', '-o', 'pinfra', '-s', '203.0.113.40', '-d', '100.65.1.21',
                       '-p', 'tcp', '--sport', '8007', '-m', 'conntrack', '--ctstate',
                       'ESTABLISHED,RELATED', '-j', 'RETURN'], forward)
        self.assertIn(['-s', '100.65.1.21', '-d', '203.0.113.40', '-o', 'wt0', '-p', 'tcp',
                       '--dport', '8007', '-j', 'MASQUERADE'], nat)
        self.assertIn('tcp sport { 8007 }', nft_filter_rule(
            ['-i', 'wt0', '-o', 'pinfra', '-s', '203.0.113.40', '-d', '100.65.1.21',
             '-p', 'tcp', '--sport', '8007', '-m', 'conntrack', '--ctstate',
             'ESTABLISHED,RELATED', '-j', 'RETURN'], 'ipv4'))

    def test_standby_has_no_pbs_backup_forward_or_nat(self):
        config = copy.deepcopy(CONFIG)
        config['backup_service'] = {'source': '198.18.1.21', 'destination': '203.0.113.40', 'port': 8007}
        plan = firewall_plan(config, 'pve-b', (0x1bd20, 0xffffffff, 0x80000000), False)
        self.assertFalse(any('203.0.113.40' in rule or '8007' in rule for rule in plan['iptables']['forward']))
        self.assertFalse(any('203.0.113.40' in rule or '8007' in rule for rule in plan['iptables']['nat']))

    def test_pbs_backup_config_rejects_wrong_source_destination_port_or_shape(self):
        source = '100.65.1.21'
        guest_destination = '100.66.1.40'
        for backup in ({'source': '203.0.113.21', 'destination': '203.0.113.40', 'port': 8007},
                       {'source': source, 'destination': guest_destination, 'port': 8007},
                       {'source': source, 'destination': '192.0.2.30', 'port': 8007},
                       {'source': source, 'destination': '203.0.113.40', 'port': 5432},
                       {'source': source, 'destination': '203.0.113.40', 'port': 8007, 'extra': True}):
            with self.subTest(backup=backup):
                config = copy.deepcopy(CONFIG)
                config['backup_service'] = backup
                with self.assertRaises(AssertionError):
                    validate_config(config)

    def test_conntrack_zone_is_only_change_without_backup_config(self):
        plan = firewall_plan(CONFIG, 'pve-a', (0x1bd20, 0xffffffff, 0x80000000), True)
        # Remove the reviewed new rule to prove every pre-existing rule is unchanged.
        plan['iptables']['raw'].remove(['-i', 'fwbr+', '-j', 'CT', '--zone', '1'])
        self.assertEqual(__import__('hashlib').sha256(
            __import__('json').dumps(plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            '2b7586f79463c137f36843be6c8249b2698f83a74b0a51868cda991df9059fce')
        config = copy.deepcopy(CONFIG)
        config['backup_service'] = None
        with self.assertRaises(AssertionError):
            validate_config(config)

    def test_backup_source_cannot_be_pinfra_boundary_or_gateway(self):
        for source in ('100.65.0.0', '100.65.255.255', '100.65.0.1'):
            with self.subTest(source=source):
                config = copy.deepcopy(CONFIG)
                config['backup_service'] = {'source': source, 'destination': '203.0.113.40', 'port': 8007}
                with self.assertRaises(AssertionError):
                    validate_config(config)

    def test_bmc_guard_precedes_all_forward_permissions(self):
        plan = firewall_plan(CONFIG, 'pve-a', (0x1bd20, 0xffffffff, 0x80000000), True)
        for family in plan.values():
            self.assertEqual(family['forward'][:2], [['-i', 'nic1', '-j', 'DROP'], ['-o', 'nic1', '-j', 'DROP']])
        for family in plan.values():
            self.assertFalse(any(rule[-1] == 'ACCEPT' for rule in family['forward']))

    def test_all_host_destinations_are_blocked_before_uplink_permission(self):
        rules = firewall_plan(CONFIG, 'pve-a', (0x1bd20, 0xffffffff, 0x80000000), True)['iptables']['forward']
        outbound = rules.index(['-i', 'pguest', '-o', 'vmbr0', '-j', 'RETURN'])
        for node in CONFIG['nodes'].values():
            for destination in (node['campus'], node['mesh']):
                blocked = rules.index(['-i', 'pguest', '-d', destination, '-j', 'DROP'])
                self.assertLess(blocked, outbound)

    def test_priority_guards_precede_legacy_filter_and_do_not_globally_accept(self):
        text = nft_guard_text(CONFIG, 'pve-a', (0x1bd20, 0xffffffff, 0x80000000), True, 'owned_guard')
        self.assertIn('hook input priority -20', text)
        self.assertIn('hook forward priority -20', text)
        self.assertIn('ip daddr 192.0.2.31 counter drop', text)
        self.assertNotIn('counter accept', text)

    def test_running_baseline_reload_cannot_be_ignored(self):
        spec = importlib.util.spec_from_file_location('production_sdn_wait_test', SCRIPTS / 'production-sdn.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.object(module, 'api', return_value={'status': 'stopped', 'exitstatus': 'OK'}), \
             patch.object(module, 'active_network_tasks', return_value={'old-task'}):
            with self.assertRaisesRegex(AssertionError, 'baseline networking task'):
                module.wait_apply(CONFIG, 'UPID:pve-a:1', {'pve-a': {'old-task'}, 'pve-b': set()})

    def test_vtep_filter_does_not_block_guest_vxlan_egress(self):
        plan = firewall_plan(CONFIG, 'pve-a', (0x1bd20, 0xffffffff, 0x80000000), True)
        for family in plan.values():
            for rule in family['raw']:
                if '-j' in rule and rule[rule.index('-j') + 1] == 'CT':
                    continue
                self.assertIn('--dst-type', rule)
                self.assertEqual(rule[rule.index('--dst-type') + 1], 'LOCAL')

    def test_guest_conntrack_zone_precedes_raw_return_on_owner_and_standby(self):
        module = load_script('production-network')
        config = copy.deepcopy(CONFIG)
        config['uplink'] = 'vmbr9'
        config['mesh_interface'] = 'wt9'
        config['vnets']['pguest']['vni'] = 999999
        validate_config(config)
        for node, active in (('pve-a', True), ('pve-b', False)):
            with self.subTest(node=node), patch.object(module, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
                plan = firewall_plan(config, node, (0x1bd20, 0xffffffff, 0x80000000), active)
                self.assertEqual(plan['iptables']['raw'][-1], ['-i', 'fwbr+', '-j', 'CT', '--zone', '1'])
                self.assertEqual(len(plan['ip6tables']['raw']), 1)
                module.install_chains(plan)
                batches = [call.kwargs['stdin'] for call in run.call_args_list
                           if call.args and call.args[0] == ['iptables-restore', '--noflush', '--wait', '10']]
                raw = next(batch for batch in batches if batch.startswith('*raw\n'))
                self.assertLess(raw.index('-A PKL-PROD-RAW -i fwbr+ -j CT --zone 1'),
                                raw.index('-A PKL-PROD-RAW -j RETURN'))
                zone_line = next(line for line in raw.splitlines() if '-j CT --zone 1' in line)
                self.assertNotIn('-s', zone_line.split())

    def test_sdn_failure_rolls_back_only_under_its_own_lock(self):
        spec = importlib.util.spec_from_file_location('production_sdn_test', SCRIPTS / 'production-sdn.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        calls = []
        def fake_api(method, path, *args):
            calls.append((method, path, args))
            if (method, path) == ('create', '/cluster/sdn/lock'):
                return 'test-lock'
            if (method, path) == ('create', '/cluster/sdn/zones'):
                raise RuntimeError('injected failure')
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'network.json'
            config.write_text(json.dumps(CONFIG))
            owner = Path(directory) / 'owner.json'
            with patch.object(module, 'OWNER_FILE', owner), patch.object(module, 'api', side_effect=fake_api), \
                 patch.object(module, 'check_cluster', return_value=([], [])), \
                 patch.object(module.os, 'geteuid', return_value=0), patch.object(module.socket, 'gethostname', return_value='pve-a'), \
                 patch.object(sys, 'argv', ['production-sdn.py', '--config', str(config), '--apply']):
                with self.assertRaisesRegex(RuntimeError, 'injected'):
                    module.main()
            self.assertFalse(owner.exists())
        self.assertIn(('create', '/cluster/sdn/rollback', ('--lock-token', 'test-lock', '--release-lock', '0')), calls)
        self.assertIn(('delete', '/cluster/sdn/lock', ('--lock-token', 'test-lock')), calls)
        self.assertFalse(any('--force' in call[2] for call in calls))

    def test_sdn_submit_accepts_json_and_preserves_vendor_diagnostics(self):
        module = load_script('production-sdn')
        upid = 'UPID:pve-a:00000001:00000002:00000003:reloadnetworkall::root@pam:'
        outputs = [(json.dumps(upid) + '\n', ''),
                   ('pve-b: reloading network config\ninfo: executing /usr/bin/dpkg -l ifupdown2\n'
                    'pve-a: reloading network config\ninfo: executing /usr/bin/dpkg -l ifupdown2\n'
                    + json.dumps(upid) + '\n',
                    'pve-b: reloading network config\ninfo: executing /usr/bin/dpkg -l ifupdown2\n'
                    'pve-a: reloading network config\ninfo: executing /usr/bin/dpkg -l ifupdown2\n'),
                   ('vendor notice with no stable format\n' + json.dumps(upid) + '\n',
                    'vendor notice with no stable format\n')]
        for output, diagnostics in outputs:
            result = subprocess.CompletedProcess([], 0, stdout=output, stderr='')
            errors = io.StringIO()
            with self.subTest(output=output), patch.object(module.subprocess, 'run', return_value=result), \
                 contextlib.redirect_stderr(errors):
                self.assertEqual(module.submit_sdn_apply(CONFIG, 'test-lock'), upid)
            if diagnostics:
                self.assertIn(diagnostics, errors.getvalue())
            else:
                self.assertEqual(errors.getvalue(), '')

    def test_sdn_submit_rejects_all_other_unexpected_results(self):
        module = load_script('production-sdn')
        valid = 'UPID:pve-a:00000001:00000002:00000003:reloadnetworkall::root@pam:'
        cases = [
            (subprocess.CompletedProcess([], 1, stdout='', stderr='permission denied'), 'PVE set'),
            (subprocess.CompletedProcess([], 0, stdout='', stderr=''), 'no task identifier'),
            (subprocess.CompletedProcess([], 0, stdout='not-json\n', stderr=''), 'invalid task identifier'),
            (subprocess.CompletedProcess([], 0, stdout='{}\n', stderr=''), 'unexpected task identifier'),
            (subprocess.CompletedProcess([], 0, stdout=json.dumps(valid.replace('pve-a', 'pve-b', 1)) + '\n', stderr=''),
             'unexpected task identifier'),
            (subprocess.CompletedProcess([], 0, stdout=json.dumps(valid.replace('reloadnetworkall', 'srvreload')) + '\n', stderr=''),
             'unexpected task identifier'),
            (subprocess.CompletedProcess([], 0, stdout=json.dumps(valid) + '\ntrailing vendor output\n', stderr=''),
             'invalid task identifier'),
        ]
        for result, message in cases:
            with self.subTest(stdout=result.stdout, returncode=result.returncode), \
                 patch.object(module.subprocess, 'run', return_value=result):
                with self.assertRaisesRegex(RuntimeError, message):
                    module.submit_sdn_apply(CONFIG, 'test-lock')

    def test_sdn_submit_failure_preserves_owner_and_pending_state(self):
        module = load_script('production-sdn')
        calls = []
        def fake_api(method, path, *args):
            calls.append((method, path, args))
            if (method, path) == ('create', '/cluster/sdn/lock'):
                return 'test-lock'
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'network.json'
            config.write_text(json.dumps(CONFIG))
            owner = Path(directory) / 'owner.json'
            with patch.object(module, 'OWNER_FILE', owner), patch.object(module, 'api', side_effect=fake_api), \
                 patch.object(module, 'submit_sdn_apply', side_effect=RuntimeError('uncertain submit')), \
                 patch.object(module, 'check_cluster', return_value=([], [])), \
                 patch.object(module, 'active_network_tasks', return_value=set()), \
                 patch.object(module, 'network_tasks', return_value={}), \
                 patch.object(module.os, 'geteuid', return_value=0), patch.object(module.socket, 'gethostname', return_value='pve-a'), \
                 patch.object(sys, 'argv', ['production-sdn.py', '--config', str(config), '--apply']):
                with self.assertRaisesRegex(RuntimeError, 'uncertain submit'):
                    module.main()
            self.assertTrue(owner.exists())
        self.assertNotIn(('create', '/cluster/sdn/rollback', ('--lock-token', 'test-lock', '--release-lock', '0')), calls)
        self.assertIn(('delete', '/cluster/sdn/lock', ('--lock-token', 'test-lock')), calls)

    def test_lock_release_failure_does_not_hide_uncertain_submit(self):
        module = load_script('production-sdn')
        def fake_api(method, path, *args):
            if (method, path) == ('create', '/cluster/sdn/lock'):
                return 'test-lock'
            if (method, path) == ('delete', '/cluster/sdn/lock'):
                raise RuntimeError('release evidence')
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'network.json'
            config.write_text(json.dumps(CONFIG))
            owner = Path(directory) / 'owner.json'
            errors = io.StringIO()
            with patch.object(module, 'OWNER_FILE', owner), patch.object(module, 'api', side_effect=fake_api), \
                 patch.object(module, 'submit_sdn_apply', side_effect=RuntimeError('primary evidence')), \
                 patch.object(module, 'check_cluster', return_value=([], [])), \
                 patch.object(module, 'active_network_tasks', return_value=set()), \
                 patch.object(module, 'network_tasks', return_value={}), \
                 patch.object(module.os, 'geteuid', return_value=0), patch.object(module.socket, 'gethostname', return_value='pve-a'), \
                 patch.object(sys, 'argv', ['production-sdn.py', '--config', str(config), '--apply']), \
                 contextlib.redirect_stderr(errors):
                with self.assertRaisesRegex(RuntimeError, 'primary evidence'):
                    module.main()
            self.assertTrue(owner.exists())
            self.assertIn('release evidence', errors.getvalue())


if __name__ == '__main__':
    unittest.main()
