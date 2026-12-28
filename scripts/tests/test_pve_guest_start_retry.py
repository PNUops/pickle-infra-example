#!/usr/bin/env python3
"""Automatic retry of a production guest start that pve-guests skipped."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS / "lib"))
import pve_guest_start as guest_start

BOOT = "11111111-1111-1111-1111-111111111111"
OLD_BOOT = "22222222-2222-2222-2222-222222222222"
SKIPPED = {"LoadState": "loaded", "ActiveState": "inactive", "ExecMainStartTimestampMonotonic": "0"}
COMMITTED = {"phase": "active", "pending": False}


def load_script(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), SCRIPTS / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def decide(state=COMMITTED, unit=SKIPPED, network_active=True, running=()):
    inventory = []
    def running_guests():
        inventory.append(True)
        return list(running)
    action, reason = guest_start.retry_decision(BOOT, state, unit, network_active, running_guests)
    return action, reason, bool(inventory)


class RetryDecisionTests(unittest.TestCase):
    def test_starts_only_after_a_skipped_start_on_a_committed_network(self):
        for state in (COMMITTED,
                      dict(COMMITTED, guest_start_recovery={"status": "COMPLETED", "boot_id": OLD_BOOT}),
                      dict(COMMITTED, guest_start_auto={"status": "FAILED", "boot_id": OLD_BOOT}),
                      dict(COMMITTED, guest_start_auto={"status": "HANDED_OVER", "boot_id": OLD_BOOT})):
            with self.subTest(state=state):
                action, _, inventory = decide(state)
                self.assertEqual(action, guest_start.RETRY_START)
                self.assertTrue(inventory)

    def test_a_start_that_already_happened_this_boot_is_a_no_op(self):
        ran = dict(SKIPPED, ActiveState="active", ExecMainStartTimestampMonotonic="8123456")
        stopped_later = dict(SKIPPED, ExecMainStartTimestampMonotonic="8123456")
        recovered = dict(COMMITTED, guest_start_recovery={"status": "COMPLETED", "boot_id": BOOT})
        for unit, state in ((ran, COMMITTED), (stopped_later, COMMITTED), (ran, None),
                            (SKIPPED, recovered),
                            (SKIPPED, dict(recovered, guest_start_auto={"status": "FAILED", "boot_id": BOOT}))):
            with self.subTest(unit=unit, state=state):
                action, _, inventory = decide(state, unit)
                self.assertEqual(action, guest_start.RETRY_SKIP)
                self.assertFalse(inventory)

    def test_guests_started_by_hand_keep_the_boot_with_the_operator(self):
        action, reason, inventory = decide(running=[202, 100001])
        self.assertEqual(action, guest_start.RETRY_HANDOVER)
        self.assertIn("[202, 100001]", reason)
        self.assertTrue(inventory)
        # Once handed over, guests the operator stops later stay stopped.
        handed = dict(COMMITTED, guest_start_auto={"status": "HANDED_OVER", "boot_id": BOOT})
        action, reason, inventory = decide(handed, running=[])
        self.assertEqual(action, guest_start.RETRY_SKIP)
        self.assertIn("took over", reason)
        self.assertFalse(inventory)
        # A handover never hides a record that needs the operator.
        unknown = dict(handed, guest_start_recovery={"status": "UNKNOWN", "boot_id": BOOT})
        self.assertEqual(decide(unknown)[0], guest_start.RETRY_BLOCKED)

    def test_waits_while_the_network_or_the_vendor_start_is_still_coming_up(self):
        self.assertEqual(decide(network_active=False)[:3:2], (guest_start.RETRY_WAIT, False))
        self.assertEqual(decide(unit=dict(SKIPPED, ActiveState="activating"))[:3:2],
                         (guest_start.RETRY_WAIT, False))

    def test_every_state_that_needs_an_operator_blocks_without_a_start(self):
        cases = (
            (COMMITTED, dict(SKIPPED, LoadState="not-found"), "not loaded"),
            (COMMITTED, dict(SKIPPED, ActiveState="failed"), "failed without"),
            (None, SKIPPED, "state is missing"),
            ({"phase": "active", "pending": True}, SKIPPED, "not committed"),
            ({"phase": "prepared", "pending": False}, SKIPPED, "not committed"),
            ({"phase": "active"}, SKIPPED, "not committed"),
            (dict(COMMITTED, guest_start_auto={"status": "FAILED", "boot_id": BOOT}), SKIPPED,
             "already failed during this boot"),
            (dict(COMMITTED, guest_start_recovery={"status": "STARTING", "boot_id": BOOT}), SKIPPED,
             "STARTING"),
            (dict(COMMITTED, guest_start_recovery={"status": "UNKNOWN", "boot_id": OLD_BOOT}), SKIPPED,
             "UNKNOWN"),
            (dict(COMMITTED, guest_start_recovery={"status": "COMPLETED"}), SKIPPED, "legacy"),
            (dict(COMMITTED, guest_start_recovery={"status": "DONE", "boot_id": OLD_BOOT}), SKIPPED,
             "unknown guest start recovery status"),
        )
        for state, unit, reason in cases:
            with self.subTest(reason=reason, state=state):
                # A blocked state is reported even while the network is still down,
                # so the operator sees it on the first tick.
                action, text, inventory = decide(state, unit, network_active=False)
                self.assertEqual(action, guest_start.RETRY_BLOCKED)
                self.assertIn(reason, text)
                self.assertFalse(inventory)

    def test_unit_properties_must_be_exactly_the_requested_ones(self):
        text = "ActiveState=inactive\nExecMainStartTimestampMonotonic=0\nLoadState=loaded\n"
        self.assertEqual(guest_start.parse_unit_properties(text), SKIPPED)
        for broken in ("ActiveState=inactive\nLoadState=loaded\n",
                       text + "ActiveState=active\n",
                       text + "garbage\n",
                       text + "SubState=dead\n"):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                guest_start.parse_unit_properties(broken)


class AutoStartGuestsTests(unittest.TestCase):
    def run_auto(self, module, state, decision, start_side_effect=None, uptime=300.0):
        with patch.object(module, 'guest_start_retry_decision', return_value=decision), \
             patch.object(module, 'boot_uptime', return_value=uptime), \
             patch.object(module, 'start_guests', side_effect=start_side_effect) as start, \
             patch.object(module, 'current_boot_id', return_value=BOOT), \
             patch.object(module, 'write_json') as write, \
             patch.object(module.time, 'time', return_value=50), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                module.auto_start_guests({}, 'pve-a', state)
            finally:
                self.output = output.getvalue()
        return start, write

    def test_no_op_decisions_exit_cleanly_without_starting(self):
        module = load_script('production-network')
        for action in (guest_start.RETRY_SKIP, guest_start.RETRY_WAIT):
            with self.subTest(action=action):
                start, write = self.run_auto(module, dict(COMMITTED), (action, "reason"))
                start.assert_not_called()
                write.assert_not_called()
                self.assertEqual(json.loads(self.output)["action"], action)

    def test_a_long_wait_fails_the_unit_without_blocking_the_next_tick(self):
        module = load_script('production-network')
        state = dict(COMMITTED)
        with self.assertRaisesRegex(RuntimeError, 'still waiting 30 minutes after boot: network'):
            self.run_auto(module, state, (guest_start.RETRY_WAIT, "network"),
                          uptime=module.GUEST_RETRY_WAIT_ALERT_SECONDS)
        with self.assertRaisesRegex(RuntimeError, 'still waiting 90 minutes after boot: MeshNotReady'):
            self.run_auto(module, state, (guest_start.RETRY_START, "go"),
                          module.MeshNotReady("network links not ready: wt0"), uptime=5400.0)
        self.assertEqual(state, COMMITTED)
        self.assertEqual(guest_start.retry_decision(BOOT, state, SKIPPED, True, list)[0],
                         guest_start.RETRY_START)

    def test_blocked_decision_fails_the_unit_with_the_reason(self):
        module = load_script('production-network')
        with self.assertRaisesRegex(RuntimeError, 'automatic guest start blocked: UNKNOWN'):
            start, _ = self.run_auto(module, dict(COMMITTED), (guest_start.RETRY_BLOCKED, "UNKNOWN"))
        self.assertIn('"blocked"', self.output)

    def test_handover_is_recorded_for_the_boot_without_starting(self):
        module = load_script('production-network')
        state = dict(COMMITTED)
        start, write = self.run_auto(module, state, (guest_start.RETRY_HANDOVER, "running"))
        start.assert_not_called()
        write.assert_called_once_with(module.STATE, state)
        self.assertEqual(state["guest_start_auto"],
                         {"status": "HANDED_OVER", "boot_id": BOOT, "recorded_at": 50})
        self.assertEqual(guest_start.retry_decision(BOOT, state, SKIPPED, True, list)[0],
                         guest_start.RETRY_SKIP)

    def test_readiness_absence_before_any_start_waits_for_the_next_tick(self):
        module = load_script('production-network')
        for failure in (module.MeshNotReady("network links not ready: wt0"),
                        module.ClusterQuorumNotReady("cluster is not quorate"),
                        module.NetBirdMarkNotReady("mark rule missing")):
            for previous in ({}, {"guest_start_recovery": {"status": "COMPLETED", "boot_id": OLD_BOOT}}):
                state = dict(COMMITTED, **previous)
                with self.subTest(failure=failure, previous=previous):
                    start, write = self.run_auto(module, state, (guest_start.RETRY_START, "go"), failure)
                    start.assert_called_once()
                    write.assert_not_called()
                    self.assertNotIn("guest_start_auto", state)
                    self.assertEqual(json.loads(self.output.splitlines()[-1])["action"], "wait")

    def test_start_reuses_the_guarded_path_and_marks_the_trigger(self):
        module = load_script('production-network')
        state = dict(COMMITTED)
        def complete(config, node, current, trigger):
            current["guest_start_recovery"] = {"status": "COMPLETED", "boot_id": BOOT, "trigger": trigger}
        start, write = self.run_auto(module, state, (guest_start.RETRY_START, "go"), complete)
        start.assert_called_once_with({}, 'pve-a', state, trigger="timer")
        write.assert_not_called()
        self.assertNotIn("guest_start_auto", state)
        self.assertEqual(guest_start.retry_decision(BOOT, state, SKIPPED, True, list)[0],
                         guest_start.RETRY_SKIP)

    def test_any_start_failure_is_recorded_once_and_blocks_the_rest_of_the_boot(self):
        module = load_script('production-network')
        def unknown(config, node, current, trigger):
            current["guest_start_recovery"] = {"status": "UNKNOWN", "boot_id": BOOT, "trigger": trigger}
            raise RuntimeError("guest start outcome is unknown")
        def not_ready_after_starting(config, node, current, trigger):
            current["guest_start_recovery"] = {"status": "STARTING", "boot_id": BOOT, "trigger": trigger}
            raise module.MeshNotReady("network links not ready: wt0")
        for failure in (AssertionError("owned priority guard changed"),
                        module.subprocess.CalledProcessError(22, ["curl"]),
                        unknown, not_ready_after_starting):
            state = dict(COMMITTED)
            with self.subTest(failure=failure):
                with self.assertRaisesRegex(RuntimeError, 'will not retry during this boot'):
                    self.run_auto(module, state, (guest_start.RETRY_START, "go"), failure)
                self.assertEqual(state["guest_start_auto"]["status"], "FAILED")
                self.assertEqual(state["guest_start_auto"]["boot_id"], BOOT)
                self.assertEqual(guest_start.retry_decision(BOOT, state, SKIPPED, True, list)[0],
                                 guest_start.RETRY_BLOCKED)

    def test_decision_inputs_come_from_the_vendor_unit_network_unit_and_local_guests(self):
        module = load_script('production-network')
        calls = []
        def fake_run(argv, **kwargs):
            calls.append(argv)
            if argv[:2] == ['systemctl', 'show']:
                return subprocess.CompletedProcess(argv, 0,
                    'LoadState=loaded\nActiveState=inactive\nExecMainStartTimestampMonotonic=0\n', '')
            if argv[:2] == ['systemctl', 'is-active']:
                return subprocess.CompletedProcess(argv, 0, '', '')
            rows = [{"vmid": 100001, "status": "stopped"}] if 'qemu' in argv[3] else [{"vmid": 202, "status": "stopped"}]
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows), '')
        with patch.object(module, 'run', side_effect=fake_run), \
             patch.object(module, 'current_boot_id', return_value=BOOT):
            self.assertEqual(module.guest_start_retry_decision(dict(COMMITTED))[0], guest_start.RETRY_START)
        self.assertEqual(calls, [
            ['systemctl', 'show', 'pve-guests.service', '-p', 'LoadState', '-p', 'ActiveState',
             '-p', 'ExecMainStartTimestampMonotonic'],
            ['systemctl', 'is-active', '--quiet', module.UNIT],
            ['/usr/bin/pvesh', 'get', '/nodes/localhost/qemu', '--output-format', 'json'],
            ['/usr/bin/pvesh', 'get', '/nodes/localhost/lxc', '--output-format', 'json']])
        self.assertFalse(any('start' in argv for argv in calls))


class RetryUnitTests(unittest.TestCase):
    def test_units_reuse_the_installed_wrapper_and_never_require_the_network(self):
        base = REPO / 'hosts/production/systemd'
        service = (base / 'pickle-pve-guest-start-retry.service').read_text()
        timer = (base / 'pickle-pve-guest-start-retry.timer').read_text()
        self.assertIn('ExecStart=/bin/bash /usr/local/libexec/example-production-network/'
                      'apply-production-network.sh auto-start-guests '
                      '--config /etc/pickle/production-network.json --apply', service)
        self.assertIn('After=pve-guests.service example-production-network.service', service)
        self.assertNotIn('Requires=', service)
        self.assertNotIn('Wants=', service)
        self.assertNotIn('Restart=', service)
        self.assertIn('Type=oneshot', service)
        self.assertIn('TimeoutStartSec=1200', service)
        self.assertIn('KillMode=process', service)
        self.assertNotIn('RemainAfterExit=', service)
        self.assertIn('OnBootSec=2min', timer)
        self.assertIn('OnUnitActiveSec=2min', timer)
        self.assertIn('WantedBy=timers.target', timer)


if __name__ == '__main__':
    unittest.main()
