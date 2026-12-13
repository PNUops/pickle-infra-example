"""Exercise failed provenance, approval and artifact admission offline."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location('delivery_preflight', Path(__file__).parents[1] / 'dev-delivery-preflight.py')
PREFLIGHT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREFLIGHT)
COMMIT = 'a' * 40
RECEIVER_CONFIG = {'maximum_bytes': {'api': 256 * 1024**2, 'console': 64 * 1024**2}}


def evidence(target='api'):
    content = b'synthetic artifact'
    repository = PREFLIGHT.REPOSITORIES[target]
    return {'target': target, 'commit': COMMIT,
            'verify': {'repository': repository, 'path': '.github/workflows/verify.yml', 'id': 10,
                       'run_attempt': 2, 'event': 'push', 'head_branch': 'develop', 'head_sha': COMMIT,
                       'status': 'completed', 'conclusion': 'success'},
            'package': {'repository': repository, 'run_id': 10, 'run_attempt': 2, 'source_sha': COMMIT,
                        'target': target, 'build_target': 'development', 'filename': 'artifact.jar' if target == 'api' else 'artifact.tar.gz',
                        'file_sha256': hashlib.sha256(content).hexdigest(), 'file_size': len(content),
                        'actions_artifact_id': 12}}


def manifest(value):
    package = value['package']
    return {'environment': 'dev', 'allowed_commits': {value['target']: COMMIT},
            'approved_artifacts': {value['target']: {COMMIT: {
                'sha256': package['file_sha256'], 'size': package['file_size']}}}}


class DeliveryPreflightTest(unittest.TestCase):
    def inspect(self, value, approved=None, content=b'synthetic artifact'):
        with tempfile.TemporaryDirectory() as temporary:
            artifact = Path(temporary) / 'artifact'
            artifact.write_bytes(content)
            return PREFLIGHT.inspect(value, approved or manifest(value), artifact, RECEIVER_CONFIG)

    def test_matching_local_candidate_is_not_deployment_authority(self):
        for target in ('api', 'console'):
            result = self.inspect(evidence(target))
            self.assertEqual(result['result'], 'local-source-and-pin-match')
            self.assertEqual(result['receiver_check_header']['action'], 'check')
            for key in ('network_or_ssh_used', 'receiver_executed', 'deployment_authorized',
                        'github_metadata_authenticated', 'live_manifest_freshness_verified'):
                self.assertIs(result[key], False)

    def test_verify_metadata_alone_is_not_a_package(self):
        value = evidence()
        approved = manifest(value)
        value['package'] = None
        result = PREFLIGHT.inspect(value, approved, receiver_config=RECEIVER_CONFIG)
        self.assertIn('deployable-package-provenance-missing', result['blockers'])
        self.assertIsNone(result['receiver_check_header'])

    def test_pull_request_main_wrong_head_and_failed_verify_are_rejected(self):
        for key, bad in (('event', 'pull_request'), ('head_branch', 'main'),
                         ('head_sha', 'b' * 40), ('conclusion', 'failure'),
                         ('status', 'in_progress'), ('repository', 'fork/pickle-api'),
                         ('path', '.github/workflows/other.yml')):
            value = evidence(); value['verify'][key] = bad
            self.assertIn('exact-develop-push-verify-not-successful', self.inspect(value)['blockers'])

    def test_cross_run_attempt_production_bundle_and_other_source_are_rejected(self):
        for key, bad in (('run_id', 11), ('run_attempt', 1), ('source_sha', 'b' * 40),
                         ('build_target', 'production'), ('filename', 'dist.zip'),
                         ('repository', 'fork/pickle-api'), ('target', 'console')):
            value = evidence(); value['package'][key] = bad
            self.assertIn('package-not-bound-to-verified-development-build', self.inspect(value)['blockers'])

    def test_local_bytes_and_archive_container_digest_are_distinct(self):
        value = evidence(); value['package']['file_sha256'] = 'c' * 64
        self.assertIn('local-artifact-size-or-sha256-mismatch', self.inspect(value)['blockers'])

    def test_missing_bytes_cannot_yield_receiver_header(self):
        value = evidence()
        result = PREFLIGHT.inspect(value, manifest(value), receiver_config=RECEIVER_CONFIG)
        self.assertIn('local-artifact-bytes-missing', result['blockers'])
        self.assertIsNone(result['receiver_check_header'])

    def test_changed_source_or_digest_pin_cannot_be_bypassed(self):
        for kind in ('commit', 'sha', 'size'):
            value = evidence(); approved = manifest(value)
            if kind == 'commit': approved['allowed_commits']['api'] = 'b' * 40
            elif kind == 'sha': approved['approved_artifacts']['api'][COMMIT]['sha256'] = 'c' * 64
            else: approved['approved_artifacts']['api'][COMMIT]['size'] = 99
            result = self.inspect(value, approved)
            self.assertIn('fixed-receiver-source-digest-or-size-pin-mismatch', result['blockers'])
            self.assertIsNone(result['receiver_check_header'])

    def test_production_manifest_and_gateway_are_invalid(self):
        value = evidence(); approved = manifest(value); approved['environment'] = 'prod'
        with self.assertRaises(PREFLIGHT.InvalidEvidence): self.inspect(value, approved)
        value['target'] = 'llm-gateway'
        with self.assertRaises(PREFLIGHT.InvalidEvidence): PREFLIGHT.inspect(value, approved)

    def test_credentials_extra_fields_and_duplicate_json_are_invalid(self):
        value = evidence(); value['ssh_key'] = 'not accepted'
        with self.assertRaises(PREFLIGHT.InvalidEvidence): PREFLIGHT.inspect(value, {})
        with self.assertRaises(PREFLIGHT.RECEIVER.Refusal):
            PREFLIGHT.json.loads('{"target":"api","target":"console"}',
                                 object_pairs_hook=PREFLIGHT.RECEIVER.unique_object)

    def test_symlink_artifact_is_invalid(self):
        value = evidence()
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / 'source'; source.write_bytes(b'synthetic artifact')
            link = Path(temporary) / 'artifact'; link.symlink_to(source)
            with self.assertRaises(PREFLIGHT.InvalidEvidence): PREFLIGHT.inspect(value, manifest(value), link, RECEIVER_CONFIG)

    def test_malformed_nested_maps_return_safe_cli_error(self):
        for kind in ('maximum-bytes-list', 'target-approval-list'):
            value = evidence(); approved = manifest(value)
            config = {'maximum_bytes': []} if kind == 'maximum-bytes-list' else RECEIVER_CONFIG
            if kind == 'target-approval-list': approved['approved_artifacts']['api'] = []
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                for name, content in (('evidence', value), ('manifest', approved), ('receiver', config)):
                    (root / name).write_text(json.dumps(content))
                result = subprocess.run([sys.executable, '-B', str(Path(__file__).parents[1] / 'dev-delivery-preflight.py'),
                    '--evidence', str(root / 'evidence'), '--manifest', str(root / 'manifest'),
                    '--receiver-config', str(root / 'receiver')], capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout)['result'], 'invalid-evidence')
                self.assertEqual(result.stderr, '')


if __name__ == '__main__':
    unittest.main()
