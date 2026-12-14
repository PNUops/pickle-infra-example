#!/usr/bin/env python3
"""Pure deployment publication candidates with synthetic provenance ports."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, replace
import json
import hashlib
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opswatch import deployment_evidence as evidence  # noqa: E402

NOW = 1000.0


def fixture(target='api', phase='APPLIED'):
    kind = evidence.RUNTIME_KINDS[target]
    bundle = 'b' * 64
    runtime = bundle if target == 'api' else 'c' * 64
    manifest = evidence.BuildManifest('build-one', target, 'a' * 40, bundle, kind, runtime)
    operation = evidence.Operation('manual-runner', 'release-one', 1, phase, target, 'prod',
                                   'a' * 40, 'd' * 40, 'e' * 64, 'build-one', 900.0)
    raw = dict(source_id=operation.source_id, operation_id=operation.operation_id, attempt=operation.attempt,
               phase=phase, target=target, environment=operation.environment, service_commit=operation.service_commit,
               tool_commit=operation.tool_commit, script_sha256=operation.script_sha256,
               manifest_id=manifest.manifest_id, bundle_sha256=bundle, started_at=910.0, completed_at=950.0,
               runtime={'kind': kind, 'sha256': runtime, 'active': True, 'observed_at': 930.0},
               health={'kind': evidence.HEALTH_KINDS[target], 'status': 'HEALTHY', 'observed_at': 940.0})
    return raw, operation, manifest, evidence.Binding('development', '예시 서비스')


def trusted(*_args):
    # Synthetic authority is a separate port, not a self-declared receipt field.
    return True


def candidate(parts, **kwargs):
    values = dict(now=NOW, authenticate_source=trusted, authenticate_manifest=trusted)
    values.update(kwargs)
    return evidence.project_apply(*parts, **values)


class DeploymentEvidenceTests(unittest.TestCase):
    def test_default_source_provenance_is_closed(self):
        result = evidence.project_apply(*fixture(), now=NOW)
        self.assertEqual(result.code, 'SOURCE_UNAUTHENTICATED')
        self.assertIsNone(result.candidate)

    def test_manifest_provenance_is_also_required(self):
        result = evidence.project_apply(*fixture(), now=NOW, authenticate_source=trusted)
        self.assertEqual(result.code, 'MANIFEST_UNAUTHENTICATED')
        self.assertIsNone(result.candidate)

    def test_missing_typed_operation_manifest_or_binding_is_held(self):
        parts = fixture()
        for index in (1, 2, 3):
            missing = list(parts)
            missing[index] = None
            result = candidate(tuple(missing))
            self.assertEqual(result.code, 'CONFIGURATION_REJECTED')
            self.assertIsNone(result.candidate)

    def test_raw_success_or_verification_claims_are_not_evidence(self):
        for field in ('success', 'source_verified', 'manifest_verified', 'trusted'):
            raw, *rest = fixture()
            raw[field] = True
            result = candidate((raw, *rest))
            self.assertEqual(result.code, 'RECEIPT_REJECTED')
            self.assertIsNone(result.candidate)

    def test_api_running_jar_matches_input_jar(self):
        parts = fixture()
        self.assertEqual(parts[0]['bundle_sha256'], parts[0]['runtime']['sha256'])
        result = candidate(parts)
        self.assertEqual(result.code, 'CANDIDATE')
        self.assertEqual(result.candidate.content, '예시 서비스 운영 적용을 마쳤어요.')

    def test_gateway_archive_maps_to_different_running_binary(self):
        parts = fixture('llm-gateway')
        self.assertNotEqual(parts[0]['bundle_sha256'], parts[0]['runtime']['sha256'])
        self.assertEqual(candidate(parts).code, 'CANDIDATE')

    def test_console_archive_maps_to_different_served_index(self):
        parts = fixture('console')
        self.assertNotEqual(parts[0]['bundle_sha256'], parts[0]['runtime']['sha256'])
        self.assertEqual(candidate(parts).code, 'CANDIDATE')

    def test_verified_rollback_has_separate_identity_and_fixed_wording(self):
        applied = candidate(fixture())
        restored = candidate(fixture(phase='ROLLED_BACK'))
        self.assertEqual(restored.code, 'CANDIDATE')
        self.assertNotEqual(applied.candidate.event_id, restored.candidate.event_id)
        self.assertEqual(restored.candidate.content, '예시 서비스 운영 이전 버전 복원을 확인했어요.')

    def test_manual_source_needs_no_github_run(self):
        raw, *rest = fixture()
        self.assertFalse(any('run_id' in key or 'repository' in key for key in raw))
        self.assertEqual(candidate((raw, *rest)).code, 'CANDIDATE')

    def test_targets_in_same_operation_have_distinct_event_identities(self):
        api = candidate(fixture())
        console = candidate(fixture('console'))
        self.assertNotEqual(api.candidate.event_id, console.candidate.event_id)

    def test_every_missing_receipt_field_is_held(self):
        initial, *rest = fixture()
        for field in initial:
            raw = deepcopy(initial)
            del raw[field]
            with self.subTest(field=field):
                self.assertIsNone(candidate((raw, *rest)).candidate)

    def test_source_operation_attempt_phase_target_environment_and_code_mismatch_are_held(self):
        changes = {'source_id': 'other-producer', 'operation_id': 'previous-release', 'attempt': 2,
                   'phase': 'ROLLED_BACK', 'target': 'console', 'environment': 'dev',
                   'service_commit': 'f' * 40, 'tool_commit': 'f' * 40, 'script_sha256': 'f' * 64,
                   'manifest_id': 'other-build', 'bundle_sha256': 'f' * 64}
        for field, value in changes.items():
            raw, *rest = fixture()
            raw[field] = value
            with self.subTest(field=field):
                self.assertIsNone(candidate((raw, *rest)).candidate)

    def test_check_preflight_stage_and_workflow_green_are_not_applied(self):
        for phase in ('CHECK', 'PREFLIGHT', 'STAGED', 'WORKFLOW_SUCCESS', 'FILES_RESTORED'):
            raw, *rest = fixture()
            raw['phase'] = phase
            result = candidate((raw, *rest))
            self.assertEqual(result.code, 'PHASE_UNSUPPORTED')
            self.assertIsNone(result.candidate)

    def test_runtime_digest_kind_and_active_observation_are_required(self):
        for field, value in (('sha256', 'f' * 64), ('kind', 'served-index'), ('active', False)):
            raw, *rest = fixture()
            raw['runtime'][field] = value
            self.assertEqual(candidate((raw, *rest)).code, 'RUNTIME_UNVERIFIED')

    def test_manifest_cannot_substitute_another_commit_target_or_runtime(self):
        raw, operation, manifest, binding = fixture('llm-gateway')
        for changed in (replace(manifest, manifest_id='other-build'), replace(manifest, service_commit='f' * 40),
                        replace(manifest, target='console', runtime_kind='served-index'),
                        replace(manifest, runtime_sha256='f' * 64), replace(manifest, bundle_sha256='f' * 64)):
            self.assertIsNone(candidate((raw, operation, changed, binding)).candidate)

    def test_health_is_required_for_apply_and_rollback(self):
        for phase in ('APPLIED', 'ROLLED_BACK'):
            for status in ('FAILED', 'UNKNOWN'):
                raw, *rest = fixture('console', phase)
                raw['health']['status'] = status
                self.assertEqual(candidate((raw, *rest)).code, 'HEALTH_UNVERIFIED')

    def test_console_file_restore_without_runtime_and_health_has_no_candidate(self):
        raw, *rest = fixture('console', 'ROLLED_BACK')
        del raw['runtime']
        del raw['health']
        raw['stderr'] = 'previous files restored'
        result = candidate((raw, *rest))
        self.assertIsNone(result.candidate)

    def test_health_kind_must_match_target(self):
        raw, *rest = fixture()
        raw['health']['kind'] = 'assets'
        self.assertEqual(candidate((raw, *rest)).code, 'HEALTH_UNVERIFIED')

    def test_old_future_and_preoperation_observations_are_held(self):
        for field, value in (('started_at', 800.0), ('completed_at', 1001.0)):
            raw, *rest = fixture()
            raw[field] = value
            self.assertEqual(candidate((raw, *rest)).code, 'OBSERVATION_OUT_OF_WINDOW')
        self.assertEqual(candidate(fixture(), now=1400.0).code, 'OBSERVATION_OUT_OF_WINDOW')
        for part in ('runtime', 'health'):
            raw, *rest = fixture()
            raw[part]['observed_at'] = 905.0
            self.assertEqual(candidate((raw, *rest)).code, 'OBSERVATION_OUT_OF_WINDOW')

    def test_source_and_manifest_callbacks_throw_or_reject_without_detail_leak(self):
        def broken(*_args):
            raise RuntimeError('sensitive exception detail')

        for field in ('authenticate_source', 'authenticate_manifest'):
            for port in (None, True, lambda *_a: False, lambda *_a: 1, broken):
                result = candidate(fixture(), **{field: port})
                self.assertIsNone(result.candidate)
                self.assertNotIn('sensitive', repr(result))

    def test_health_before_runtime_selection_is_held_for_apply_and_rollback(self):
        for phase in ('APPLIED', 'ROLLED_BACK'):
            raw, *rest = fixture(phase=phase)
            raw['health']['observed_at'] = 920.0
            result = candidate((raw, *rest))
            self.assertEqual(result.code, 'OBSERVATION_OUT_OF_WINDOW')
            self.assertIsNone(result.candidate)

    def test_recent_completion_does_not_refresh_old_observations(self):
        for phase in ('APPLIED', 'ROLLED_BACK'):
            for runtime_at, health_at in ((650.0, 660.0), (650.0, 940.0)):
                raw, operation, manifest, binding = fixture(phase=phase)
                raw['started_at'] = 600.0
                raw['runtime']['observed_at'] = runtime_at
                raw['health']['observed_at'] = health_at
                result = candidate((raw, replace(operation, not_before=500.0), manifest, binding))
                self.assertEqual(result.code, 'OBSERVATION_OUT_OF_WINDOW')
                self.assertIsNone(result.candidate)

    def test_unknown_personal_uri_filename_and_environment_fields_never_appear(self):
        for field in ('filename', 'uri', 'error', 'person', 'environment_values'):
            raw, *rest = fixture()
            raw[field] = 'private input https://example.invalid/path'
            result = candidate((raw, *rest))
            self.assertEqual(result.code, 'RECEIPT_REJECTED')
            self.assertNotIn('private input', repr(result))
            self.assertNotIn('https://', repr(result))

    def test_private_content_has_only_fixed_alias_environment_and_phase(self):
        raw, operation, manifest, binding = fixture('console')
        result = candidate((raw, operation, manifest, binding))
        self.assertEqual(result.candidate.content, '예시 서비스 운영 적용을 마쳤어요.')
        self.assertNotIn(manifest.service_commit[:8], result.candidate.content)
        public = candidate((raw, operation, manifest, replace(binding, show_commit=True)))
        self.assertIn(manifest.service_commit[:8], public.candidate.content)
        self.assertNotIn('https://', public.candidate.content)

    def test_provenance_ports_receive_separate_typed_build_and_operation(self):
        raw, operation, manifest, binding = fixture('llm-gateway')
        calls = []

        def source(receipt, selected):
            calls.append(('source', selected))
            self.assertEqual(receipt, raw)
            return True

        def build(selected):
            calls.append(('manifest', selected))
            self.assertEqual(selected.bundle_sha256, raw['bundle_sha256'])
            self.assertEqual(selected.runtime_sha256, raw['runtime']['sha256'])
            return True

        self.assertEqual(candidate((raw, operation, manifest, binding),
                                   authenticate_source=source, authenticate_manifest=build).code, 'CANDIDATE')
        self.assertEqual(calls, [('source', operation), ('manifest', manifest)])

    def test_input_and_typed_configuration_remain_immutable(self):
        parts = fixture()
        before = deepcopy(parts)

        def source(receipt, _selected):
            receipt.clear()
            return True

        result = candidate(parts, authenticate_source=source)
        self.assertEqual(result.code, 'CANDIDATE')
        self.assertEqual(parts, before)
        self.assertEqual(json.dumps(asdict(result.candidate), sort_keys=True),
                         json.dumps(asdict(candidate(parts).candidate), sort_keys=True))


class PostOperationCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        script = Path(__file__).resolve().parents[2] / 'scripts' / 'deploy-environment.py'
        spec = importlib.util.spec_from_file_location('captured_deploy_helper', script)
        self.deploy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.deploy)
        self.script_sha = hashlib.sha256(script.read_bytes()).hexdigest()

    def produced(self, target='api', phase='APPLIED'):
        _raw, operation, manifest, binding = fixture(target, phase)
        operation = replace(operation, script_sha256=self.script_sha)
        entry = {'ctid': 1, 'webroot': '/srv/example'}
        guest = mock.Mock(return_value=SimpleNamespace(stdout=manifest.runtime_sha256 + ' artifact\n'))
        with mock.patch.object(self.deploy, 'RECEIPTS', Path(self.temporary.name)), \
             mock.patch.object(self.deploy.time, 'time', return_value=950.0), \
             mock.patch.object(self.deploy, 'active_link', return_value='/srv/example/current'), \
             mock.patch.object(self.deploy, 'verify_running_artifact') as verify, \
             mock.patch.object(self.deploy, 'guest', guest):
            # This invokes the real receipt writer, with every guest operation stubbed.
            self.deploy.write_receipt('prod', target, operation.service_commit, entry)
            if target != 'console':
                verify.assert_called_once_with(entry, target, manifest.runtime_sha256)
        legacy = json.loads((Path(self.temporary.name) / 'prod' / f'{target}.json').read_text())
        before = {'identity': 'runtime-one', 'kind': manifest.runtime_kind, 'sha256': manifest.runtime_sha256,
                  'active': True, 'observed_at': 1010.0}
        health = {'kind': evidence.HEALTH_KINDS[target], 'status': 'HEALTHY', 'observed_at': 1020.0,
                  'runtime_identity': 'runtime-one', 'runtime_sha256': manifest.runtime_sha256}
        after = dict(before, observed_at=1030.0)
        return operation, manifest, binding, legacy, before, health, after

    def capture(self, parts, **overrides):
        operation, manifest, binding, legacy, before, health, after = parts
        runtimes = iter([before, after])
        clocks = iter([1000.0, 1040.0])
        ports = dict(read_receipt=lambda _operation: legacy,
                     observe_runtime=lambda _operation, _manifest: next(runtimes),
                     observe_health=lambda _operation, _before: health, clock=lambda: next(clocks),
                     authenticate_source=trusted, authenticate_manifest=trusted)
        ports.update(overrides)
        return evidence.capture_after_operation(operation, manifest, binding, **ports)

    def test_real_legacy_receipt_writer_composes_with_stub_observation_for_each_target(self):
        for target in ('api', 'llm-gateway', 'console'):
            parts = self.produced(target)
            order = []
            runtimes = iter([parts[4], parts[6]])

            def runtime(_operation, _manifest):
                order.append('runtime')
                return next(runtimes)

            def health(_operation, selected):
                order.append('health')
                self.assertEqual(selected['identity'], 'runtime-one')
                return parts[5]

            def source(trace, operation):
                self.assertEqual(operation.script_sha256, self.script_sha)
                self.assertEqual(trace['legacy_receipt'], parts[3])
                self.assertEqual(trace['runtime_before']['identity'], trace['runtime_after']['identity'])
                self.assertEqual(trace['health']['runtime_identity'], trace['runtime_before']['identity'])
                return True

            result = self.capture(parts, observe_runtime=runtime, observe_health=health, authenticate_source=source)
            self.assertEqual(result.code, 'CANDIDATE')
            self.assertEqual(order, ['runtime', 'health', 'runtime'])
            if target != 'api':
                self.assertNotEqual(parts[1].bundle_sha256, parts[4]['sha256'])

    def test_capture_defaults_closed_without_invoking_observation_ports(self):
        operation, manifest, binding, *_rest = self.produced()
        blocked = mock.Mock(side_effect=AssertionError('observation must not run'))
        result = evidence.capture_after_operation(operation, manifest, binding, read_receipt=blocked)
        self.assertEqual(result.code, 'SOURCE_UNAUTHENTICATED')
        blocked.assert_not_called()
        self.assertEqual(self.capture(self.produced(), authenticate_manifest=None).code, 'MANIFEST_UNAUTHENTICATED')

    def test_legacy_receipt_alone_or_missing_observation_port_is_insufficient(self):
        self.assertEqual(self.capture(self.produced(), observe_health=None).code, 'OBSERVATION_PORTS_REQUIRED')
        operation, manifest, binding, *_rest = self.produced()
        result = evidence.capture_after_operation(operation, manifest, binding,
                                                   authenticate_source=trusted, authenticate_manifest=trusted)
        self.assertIsNone(result.candidate)

    def test_restarted_runtime_or_changed_hash_prevents_candidate(self):
        for changed in ({'identity': 'runtime-two'}, {'sha256': 'f' * 64}, {'active': False}):
            parts = list(self.produced())
            parts[6].update(changed)
            self.assertEqual(self.capture(parts).code, 'RUNTIME_CHANGED')

    def test_missing_identity_or_unrelated_health_prevents_candidate(self):
        parts = list(self.produced())
        del parts[4]['identity']
        self.assertEqual(self.capture(parts).code, 'OBSERVATION_REJECTED')
        for changed in ({'runtime_identity': 'runtime-two'}, {'runtime_sha256': 'f' * 64}, {'status': 'UNKNOWN'}):
            parts = list(self.produced())
            parts[5].update(changed)
            self.assertEqual(self.capture(parts).code, 'HEALTH_UNVERIFIED')

    def test_receipt_linkage_and_old_operation_are_checked(self):
        for changed in ({'commit': 'f' * 40}, {'environment': 'dev'}, {'completed_at': 800.0},
                        {'artifact_sha256': 'f' * 64}):
            parts = list(self.produced())
            parts[3].update(changed)
            self.assertIsNone(self.capture(parts).candidate)

    def test_console_restore_text_and_self_attestation_are_not_proof(self):
        parts = list(self.produced('console', 'ROLLED_BACK'))
        parts[3]['success'] = True
        parts[3]['source_verified'] = True
        parts[3]['stderr'] = 'files restored'
        self.assertEqual(self.capture(parts).code, 'LEGACY_RECEIPT_MISMATCH')

    def test_verified_rollback_can_be_observed_without_running_deployment(self):
        result = self.capture(self.produced('console', 'ROLLED_BACK'))
        self.assertEqual(result.code, 'CANDIDATE')
        self.assertEqual(result.candidate.content, '예시 서비스 운영 이전 버전 복원을 확인했어요.')

    def test_unknown_observation_and_provenance_exceptions_have_no_publication(self):
        def unavailable(*_args):
            raise TimeoutError('private source URI')

        result = self.capture(self.produced(), observe_runtime=unavailable)
        self.assertEqual(result.code, 'OBSERVATION_UNAVAILABLE')
        self.assertNotIn('private', repr(result))
        self.assertIsNone(self.capture(self.produced(), authenticate_source=unavailable).candidate)
        self.assertIsNone(self.capture(self.produced(), authenticate_manifest=lambda *_a: False).candidate)

    def test_bracketing_observations_are_ordered_fresh_and_not_mutated(self):
        parts = self.produced()
        before = deepcopy(parts)
        self.assertEqual(self.capture(parts).code, 'CANDIDATE')
        self.assertEqual(parts, before)
        changed = list(deepcopy(parts))
        changed[6]['observed_at'] = 1015.0
        self.assertEqual(self.capture(changed).code, 'OBSERVATION_OUT_OF_WINDOW')
        clocks = iter([1000.0, 1400.0])
        self.assertIsNone(self.capture(parts, clock=lambda: next(clocks)).candidate)


if __name__ == '__main__':
    unittest.main(verbosity=1)
