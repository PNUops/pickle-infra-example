"""Regression tests for CPU isolation rebind policy, custody, and recovery."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


TOOL = Path(__file__).resolve().parents[1] / 'cpu-isolation-rebind.py'
SPEC = importlib.util.spec_from_file_location('cpu_isolation_rebind', TOOL)
rebind = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rebind)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.old = {'schema_version': 1, 'expected_kernel': '7.0.14-15-pve',
                    'expected_pve_release': '9.2.11', 'physical_cores': 16}
        self.new = {**self.old, 'schema_version': 2,
                    'expected_kernel_alternatives': ['7.0.14-32-pve']}

    def test_retains_old_boot_while_qualifying_exact_alternate(self):
        rebind.verify_compatible_policy(self.old, self.new)

    def test_rejects_policy_and_hypervisor_changes(self):
        for field, value in (('physical_cores', 12), ('expected_pve_release', '9.3.1'),
                             ('parked_ct_ids', [])):
            with self.subTest(field=field), self.assertRaises(rebind.RebindError):
                rebind.verify_compatible_policy(self.old, {**self.new, field: value})

    def test_rejects_losing_a_verified_boot_entry(self):
        with self.assertRaises(rebind.RebindError):
            rebind.verify_compatible_policy(
                self.new, {**self.old, 'expected_kernel': '7.0.14-32-pve'})


class ReplaceTests(unittest.TestCase):
    def test_replaces_only_the_exact_file_and_keeps_mode(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(rebind, 'directory'):
            path = Path(folder) / 'candidate'
            path.write_bytes(b'old')
            path.chmod(0o600)
            with patch.object(rebind, 'read', side_effect=lambda p: (p.read_bytes(), p.stat().st_mode & 0o777)):
                rebind.replace(path, (b'old', 0o600), (b'new', 0o600))
                with self.assertRaises(rebind.RebindError):
                    rebind.replace(path, (b'old', 0o600), (b'wrong', 0o700))
            self.assertEqual(path.read_bytes(), b'new')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_refuses_a_change_detected_after_staging(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(rebind, 'directory'):
            path = Path(folder) / 'candidate'
            path.write_bytes(b'foreign')
            with patch.object(rebind, 'read', side_effect=[(b'old', 0o600), (b'foreign', 0o600)]):
                with self.assertRaises(rebind.RebindError):
                    rebind.replace(path, (b'old', 0o600), (b'new', 0o600))
            self.assertEqual(path.read_bytes(), b'foreign')
            self.assertEqual(list(path.parent.iterdir()), [path])


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.old = {name: (f'old-{name}'.encode(), 0o600) for name in rebind.RECORD_PATHS}
        self.new = {name: (f'new-{name}'.encode(), 0o600) for name in rebind.RECORD_PATHS}

    def test_restores_only_the_changed_subset(self):
        current = self.old | {name: self.new[name] for name in ('program', 'hook', 'authority')}
        with patch.object(rebind, 'current_bundle', side_effect=[current, self.old]), patch.object(rebind, 'replace') as replace:
            rebind.restore_exact(self.old, self.new)
        self.assertEqual([c.args[0] for c in replace.call_args_list],
                         [rebind.RECORD_PATHS[name] for name in ('authority', 'hook', 'program')])

    def test_foreign_custody_prevents_any_rollback_write(self):
        current = self.new | {'policy': (b'foreign', 0o600)}
        with patch.object(rebind, 'current_bundle', return_value=current), patch.object(rebind, 'replace') as replace:
            with self.assertRaises(rebind.RebindError):
                rebind.restore_exact(self.old, self.new)
        replace.assert_not_called()

    def test_interrupted_program_upgrade_recovers_before_full_digest_check(self):
        self.old['policy'] = (rebind.encode({'node': 'example-node'}), 0o600)
        before = {'boot_id': 'same-boot', 'guests': []}
        intent = {'node': 'example-node', 'old': rebind.bundle_hashes(self.old),
                  'new': rebind.bundle_hashes(self.new), 'boot_id': before['boot_id'],
                  'unchanged_runtime_masks': True}
        active = self.old | {'program': self.new['program']}
        core = Mock()
        core.validate_config.side_effect = lambda value: value
        core.load_json.side_effect = json.loads
        core.observe.return_value = before

        def verify(*args, **kwargs):
            if active != self.old:
                raise rebind.RebindError('mixed program and hook')
            return {'verified': True}

        core.verify.side_effect = verify
        with tempfile.TemporaryDirectory() as folder:
            backups = Path(folder)
            attempt = backups / ('pickle-cpu-isolation-' + 'a' * 32)
            records = {attempt/'before.json': (rebind.encode(before), 0o600),
                       attempt/'rebind-intent.json': (rebind.encode(intent), 0o600)}
            for name in rebind.RECORD_PATHS:
                records[attempt/'rebind-prior'/name] = self.old[name]
                records[attempt/'rebind-candidate'/name] = self.new[name]

            def replace(path, expected, replacement):
                key = next(name for name, target in rebind.RECORD_PATHS.items() if target == path)
                self.assertEqual(active[key], expected)
                active[key] = replacement

            with patch.multiple(rebind, BACKUPS=backups, directory=Mock(),
                                cpu_unit_active=Mock(), read=Mock(side_effect=records.__getitem__),
                                module=Mock(return_value=core), current_bundle=Mock(side_effect=lambda: dict(active)),
                                replace=Mock(side_effect=replace), save=Mock()):
                rebind.recover_interrupted(attempt)
        self.assertEqual(active, self.old)
        core.validate_observation.assert_called_once()
        core.installed_custody.assert_called_once()
        core.verify.assert_called_once()

    def test_failed_marker_does_not_prevent_rollback(self):
        before = {'boot_id': 'same-boot', 'guests': []}
        old_core = Mock()
        policy = {'node': 'example-node'}
        plan = (old_core, Mock(), policy, policy, before, self.new, {'nonce': 'a' * 32})

        def save(path, value, mode=0o600):
            if path.name == 'rebind-incomplete.json':
                raise OSError('cannot persist incomplete marker')

        with tempfile.TemporaryDirectory() as folder:
            with patch.multiple(rebind, BACKUPS=Path(folder), directory=Mock(),
                                current_bundle=Mock(return_value=self.old), save=Mock(side_effect=save),
                                replace=Mock(side_effect=OSError('asset write failed')),
                                restore_exact=Mock(), verify_after=Mock()):
                with self.assertRaises(OSError):
                    rebind.rebind(self.old, plan)
                rebind.restore_exact.assert_called_once_with(self.old, self.new)
                rebind.verify_after.assert_called_once()
        old_core.installed_custody.assert_called_once_with(policy)


if __name__ == '__main__':
    unittest.main()
