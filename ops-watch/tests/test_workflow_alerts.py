#!/usr/bin/env python3
"""Offline projection, durable claims and destination acknowledgement tests."""
from __future__ import annotations

from copy import deepcopy
from functools import partial
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opswatch import notify, workflow_alerts as alerts  # noqa: E402
from opswatch.util import OpsError, atomic_json  # noqa: E402

CHANNEL = '2' * 18
MESSAGE = '3' * 18
WEBHOOK = 'https://discord.com/api/webhooks/' + '1' * 18 + '/' + 'x' * 64
NOW = 1000.0


def policy(**changes):
    values = dict(binding_id='development', channel_id=CHANNEL,
                  sources=(alerts.Source(11, 22, '예시 서비스', 'sample/service'),))
    values.update(changes)
    return alerts.Policy(**values)


def metadata(number=1, attempt=1, conclusion='failure', **changes):
    value = dict(repository_id=11, workflow_id=22, run_id=100 + number,
                 run_number=number, run_attempt=attempt, event='push', ref='refs/heads/develop',
                 status='completed', conclusion=conclusion, head_sha='a' * 40,
                 jobs={'verify': {'status': 'completed', 'conclusion': conclusion}})
    value.update(changes)
    return value


def trusted(_metadata):
    # Test authority is an injected port, never a field inside supplied JSON.
    return True


def admitted(_binding, _channel, _payload):
    return True


def project(value, state=None, selected=None, **kwargs):
    selected = selected or policy()
    state = alerts.new_state(selected) if state is None else state
    return alerts.project(value, state, selected, now=NOW, authenticate=trusted, **kwargs)


class FakeResponse:
    status = 200

    def __init__(self, value=None, raw=None):
        self.raw = json.dumps(value).encode() if raw is None else raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def read(self, size):
        return self.raw[:size]


class FakeOpener:
    def __init__(self, response=None, error=None, get_response=None, get_error=None):
        self.response = response or FakeResponse({'id': MESSAGE, 'channel_id': CHANNEL})
        self.error = error
        self.get_response = get_response or FakeResponse({'id': '1' * 18, 'channel_id': CHANNEL})
        self.get_error = get_error
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if request.get_method() == 'GET':
            if self.get_error:
                raise self.get_error
            return self.get_response
        if self.error:
            raise self.error
        return self.response


class ProjectionTests(unittest.TestCase):
    def test_authentication_defaults_closed(self):
        selected = policy()
        state = alerts.new_state(selected)
        result = alerts.project(metadata(), state, selected, now=NOW)
        self.assertEqual(result.code, 'INPUT_UNAUTHENTICATED')
        self.assertEqual(result.state, state)

    def test_trust_claim_in_json_is_not_authentication(self):
        selected = policy()
        raw = metadata(trusted=True)
        result = alerts.project(raw, alerts.new_state(selected), selected, now=NOW)
        self.assertEqual(result.code, 'METADATA_REJECTED')
        self.assertEqual(result.state['outbox'], [])

    def test_false_or_failing_authentication_cannot_advance_cursor(self):
        selected = policy()
        state = alerts.new_state(selected)

        def broken(_run):
            raise RuntimeError('untrusted exception detail')

        for authenticate in (lambda _run: False, lambda _run: 1, broken, True):
            result = alerts.project(metadata(), state, selected, now=NOW, authenticate=authenticate)
            self.assertEqual(result.code, 'INPUT_UNAUTHENTICATED')
            self.assertEqual(result.state, state)

    def test_initial_success_is_quiet(self):
        result = project(metadata(conclusion='success'))
        self.assertEqual(result.code, 'CURSOR_ONLY')
        self.assertEqual(result.state['outbox'], [])

    def test_failure_repeat_and_recovery_emit_once_each(self):
        first = project(metadata())
        duplicate = project(metadata(), first.state)
        repeat = project(metadata(2), duplicate.state)
        recovered = project(metadata(3, conclusion='success'), repeat.state)
        again = project(metadata(4, conclusion='success'), recovered.state)
        self.assertEqual(duplicate.code, 'DUPLICATE_RUN')
        self.assertEqual([row['kind'] for row in again.state['outbox']], ['FAILED', 'RECOVERED'])

    def test_rerun_recovers_same_run_with_new_attempt(self):
        failed = project(metadata())
        recovered = project(metadata(attempt=2, conclusion='success'), failed.state)
        self.assertEqual(recovered.code, 'ENQUEUED')
        self.assertNotEqual(failed.event_id, recovered.event_id)
        self.assertEqual(recovered.state['outbox'][-1]['run']['run_id'], 101)

    def test_recovery_wording_does_not_assume_prior_alert_was_received(self):
        selected = policy(sources=(alerts.Source(11, 22, '서비스'),))
        for delivery in ('PENDING', 'UNCERTAIN', 'SENT'):
            failed = project(metadata(), selected=selected).state
            failed['outbox'][0].update(delivery=delivery,
                                       message_id=MESSAGE if delivery == 'SENT' else None)
            recovered = project(metadata(2, conclusion='success'), failed, selected)
            self.assertEqual(recovered.state['outbox'][-1]['kind'], 'RECOVERED')
            self.assertEqual(json.loads(recovered.state['outbox'][-1]['payload']),
                             {'content': '서비스 develop 검증 통과를 확인했어요.'})
        healthy = project(metadata(conclusion='success'), selected=selected)
        self.assertEqual(healthy.state['outbox'], [])

    def test_old_success_failure_and_old_rerun_cannot_replace_latest(self):
        latest = project(metadata(3))
        for value in (metadata(1, conclusion='success'), metadata(1), metadata(2, attempt=10, conclusion='success')):
            result = project(value, latest.state)
            self.assertEqual(result.code, 'OLDER_RUN')
            self.assertEqual(result.state, latest.state)

    def test_success_on_other_branch_does_not_recover_failure(self):
        failed = project(metadata())
        result = project(metadata(2, conclusion='success', ref='refs/heads/main'), failed.state)
        self.assertEqual(len(result.state['outbox']), 1)
        self.assertEqual(result.state['streams'][alerts.stream_key(metadata())]['condition'], 'FAILED')

    def test_cancelled_run_does_not_recover_and_blocks_older_rerun(self):
        failed = project(metadata())
        cancelled = project(metadata(2, conclusion='cancelled'), failed.state)
        old = project(metadata(attempt=2, conclusion='success'), cancelled.state)
        self.assertEqual(len(cancelled.state['outbox']), 1)
        self.assertEqual(old.code, 'OLDER_RUN')

    def test_ignored_outcomes_do_not_recover(self):
        failed = project(metadata())
        for conclusion in ('cancelled', 'skipped', 'neutral', 'action_required', 'stale', None):
            result = project(metadata(2, conclusion=conclusion), failed.state)
            self.assertEqual(len(result.state['outbox']), 1)

    def test_partial_success_waits_for_all_selected_jobs(self):
        selected = policy(sources=(alerts.Source(11, 22, '서비스', required_jobs=('verify', 'audit')),))
        failed = project(metadata(), selected=selected)
        partial_run = metadata(2, conclusion='success')
        partial_result = project(partial_run, failed.state, selected)
        self.assertEqual(len(partial_result.state['outbox']), 1)
        full = deepcopy(partial_run)
        full['jobs']['audit'] = {'status': 'completed', 'conclusion': 'success'}
        recovered = project(full, partial_result.state, selected)
        self.assertEqual(recovered.code, 'ENQUEUED')
        self.assertEqual(recovered.state['outbox'][-1]['kind'], 'RECOVERED')

    def test_nonterminal_then_completed_result_is_accepted(self):
        queued = project(metadata(status='queued', conclusion=None, jobs={}))
        completed = project(metadata(), queued.state)
        self.assertEqual(completed.code, 'ENQUEUED')

    def test_same_attempt_contradiction_is_held(self):
        failed = project(metadata())
        conflicting = project(metadata(conclusion='success'), failed.state)
        self.assertEqual(conflicting.code, 'RUN_IDENTITY_CONFLICT')
        self.assertEqual(conflicting.state, failed.state)

    def test_run_identity_cannot_move_to_different_sha_or_number(self):
        failed = project(metadata())
        for value in (metadata(attempt=2, head_sha='b' * 40), metadata(2, run_id=101)):
            result = project(value, failed.state)
            self.assertEqual(result.code, 'RUN_IDENTITY_CONFLICT')

    def test_pr_dispatch_and_other_ref_are_out_of_scope(self):
        for changes in ({'event': 'pull_request'}, {'event': 'workflow_dispatch'}, {'ref': 'other'}):
            result = project(metadata(**changes))
            self.assertEqual(result.code, 'OUT_OF_SCOPE')
            self.assertEqual(result.state['streams'], {})

    def test_unknown_fields_identifiers_and_sha_are_rejected(self):
        for changes in ({'title': 'private text'}, {'author': 'someone'}, {'html_url': 'https://example.invalid/'},
                        {'repository_id': 99}, {'workflow_id': 99}, {'head_sha': 'not-a-sha'},
                        {'run_id': True}, {'status': []}):
            result = project(metadata(**changes))
            self.assertEqual(result.code, 'METADATA_REJECTED')
            self.assertEqual(result.state['outbox'], [])

    def test_public_link_is_constructed_and_private_label_has_no_source_details(self):
        public = project(metadata()).state['outbox'][0]['payload']
        self.assertIn('https://github.com/sample/service/actions/runs/101', public)
        selected = policy(sources=(alerts.Source(11, 22, '비공개 서비스'),))
        private = json.loads(project(metadata(), selected=selected).state['outbox'][0]['payload'])['content']
        self.assertEqual(private, '비공개 서비스 develop 검증에 실패했어요.')

    def test_outbox_capacity_holds_cursor_and_recovery_together(self):
        selected = policy(max_outbox=1)
        failed = project(metadata(), selected=selected)
        held = project(metadata(2, conclusion='success'), failed.state, selected)
        self.assertEqual(held.code, 'STATE_CAPACITY_HOLD')
        self.assertEqual(held.state, failed.state)

    def test_stream_and_byte_capacity_hold_without_partial_progress(self):
        selected = policy(max_streams=1)
        initial = project(metadata(conclusion='success'), selected=selected)
        held = project(metadata(2, ref='refs/heads/main'), initial.state, selected)
        self.assertEqual(held.code, 'STATE_CAPACITY_HOLD')
        self.assertEqual(held.state, initial.state)
        selected = policy(max_bytes=1024)
        held = project(metadata(), selected=selected)
        self.assertEqual(held.code, 'STATE_CAPACITY_HOLD')
        self.assertEqual(held.state, alerts.new_state(selected))

    def test_project_does_not_mutate_input_or_previous_state(self):
        selected = policy()
        state = alerts.new_state(selected)
        raw = metadata()
        before = deepcopy((raw, state))
        project(raw, state, selected)
        self.assertEqual((raw, state), before)

    def test_success_with_a_nonpassing_required_job_cannot_recover(self):
        failed = project(metadata())
        partial_run = metadata(2, conclusion='success', jobs={
            'verify': {'status': 'completed', 'conclusion': 'skipped'}})
        result = project(partial_run, failed.state)
        self.assertEqual(len(result.state['outbox']), 1)
        self.assertEqual(result.state['streams'][alerts.stream_key(partial_run)]['condition'], 'FAILED')


class JsonStateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / 'delivery'
        self.selected = policy()

    def open(self, **kwargs):
        return alerts.JsonState(self.directory, self.selected, **kwargs)

    def ingest(self, store, value=None):
        return store.ingest(value or metadata(), now=NOW, authenticate=trusted)

    def sender(self, _webhook, _payload, *, expected_channel_id, before_post):
        self.assertEqual(expected_channel_id, CHANNEL)
        self.assertTrue(before_post())
        return {'delivery': 'SENT', 'code': 'ACKNOWLEDGED', 'message_id': MESSAGE}

    def test_restart_preserves_sent_and_deduplicates(self):
        with self.open() as store:
            self.ingest(store)
            self.assertEqual(store.dispatch(WEBHOOK, admit=admitted, now=NOW, sender=self.sender), 1)
        with self.open() as store:
            self.assertEqual(self.ingest(store).code, 'DUPLICATE_RUN')
            self.assertEqual(store.dispatch(WEBHOOK, admit=admitted, now=NOW + 600, sender=self.sender), 0)
            self.assertEqual(store.outbox(['SENT'])[0]['message_id'], MESSAGE)

    def test_default_authentication_writes_no_event_state(self):
        with self.open() as store:
            result = store.ingest(metadata(), now=NOW)
            self.assertEqual(result.code, 'INPUT_UNAUTHENTICATED')
        self.assertFalse((self.directory / 'state.json').exists())

    def test_private_file_modes_and_locked_collision(self):
        with self.open() as store:
            self.ingest(store)
            for name in ('state.json', 'delivery.lock'):
                self.assertEqual(stat.S_IMODE((self.directory / name).stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
            with self.assertRaises(BlockingIOError):
                with self.open():
                    self.fail('second adapter acquired the same lock')

    def test_symlink_or_permissive_state_is_refused_without_reset(self):
        with self.open() as store:
            self.ingest(store)
        path = self.directory / 'state.json'
        original = path.read_bytes()
        path.chmod(0o644)
        with self.assertRaises(OpsError):
            with self.open():
                pass
        self.assertEqual(path.read_bytes(), original)
        path.chmod(0o600)
        copy = self.directory / 'original.json'
        path.rename(copy)
        path.symlink_to(copy.name)
        with self.assertRaises(OSError):
            with self.open():
                pass
        self.assertEqual(copy.read_bytes(), original)

    def test_policy_binding_change_is_held_without_reset(self):
        with self.open() as store:
            self.ingest(store)
        original = (self.directory / 'state.json').read_bytes()
        with self.assertRaises(OpsError):
            with alerts.JsonState(self.directory, policy(channel_id='4' * 18)):
                pass
        self.assertEqual((self.directory / 'state.json').read_bytes(), original)

    def test_fifo_leaves_are_refused_without_waiting_for_a_writer(self):
        program = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from opswatch import workflow_alerts as alerts
from opswatch.util import OpsError
policy = alerts.Policy('development', '2' * 18, (alerts.Source(11, 22, 'service'),))
try:
    with alerts.JsonState(Path(sys.argv[2]), policy):
        pass
except OpsError:
    raise SystemExit(0)
raise SystemExit(3)
'''
        for leaf in ('state.json', 'delivery.lock'):
            directory = Path(self.temporary.name) / leaf.replace('.', '-')
            directory.mkdir(mode=0o700)
            os.mkfifo(directory / leaf, 0o600)
            result = subprocess.run([sys.executable, '-B', '-c', program,
                                     str(Path(__file__).resolve().parents[1]), str(directory)],
                                    capture_output=True, text=True, timeout=2)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(stat.S_ISFIFO((directory / leaf).lstat().st_mode))

    def test_cursor_and_enqueue_share_one_atomic_snapshot(self):
        snapshots = []

        def writer(path, value):
            snapshots.append(deepcopy(value))
            atomic_json(path, value)

        with self.open(writer=writer) as store:
            self.ingest(store)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(len(snapshots[0]['streams']), 1)
        self.assertEqual(len(snapshots[0]['outbox']), 1)

    def test_failed_enqueue_write_does_not_advance_memory_or_disk(self):
        def failing(_path, _value):
            raise OSError('synthetic write failure')

        with self.open(writer=failing) as store:
            initial = deepcopy(store.state)
            with self.assertRaises(OSError):
                self.ingest(store)
            self.assertEqual(store.state, initial)
            with self.assertRaises(OpsError):
                self.ingest(store)
        self.assertFalse((self.directory / 'state.json').exists())
        with self.open() as store:
            self.assertEqual(self.ingest(store).code, 'ENQUEUED')

    def test_claim_is_on_disk_before_sender_and_lock_stays_held(self):
        with self.open() as store:
            self.ingest(store)

            def sender(*args, **kwargs):
                saved = json.loads((self.directory / 'state.json').read_text())
                self.assertEqual(saved['outbox'][0]['delivery'], 'ATTEMPTED')
                self.assertEqual(saved['outbox'][0]['attempts'], 1)
                with self.assertRaises(BlockingIOError):
                    with self.open():
                        pass
                return self.sender(*args, **kwargs)

            store.dispatch(WEBHOOK, admit=admitted, now=NOW, sender=sender)

    def test_interrupted_claim_is_not_resent_after_restart(self):
        with self.open() as store:
            self.ingest(store)
            row = store.outbox(['PENDING'])[0]
            store.update_outbox(row['id'], delivery='ATTEMPTED', attempts=1)
        with self.open() as store:
            store.dispatch(WEBHOOK, admit=admitted, now=NOW + 600, sender=lambda *_a, **_k: self.fail('replayed claim'))
            self.assertEqual(store.outbox(['UNCERTAIN'])[0]['code'], 'INTERRUPTED')

    def test_result_write_failure_leaves_claim_and_never_replays(self):
        writes = []
        calls = []

        def writer(path, value):
            writes.append(deepcopy(value))
            if len(writes) == 3:
                raise OSError('synthetic result write failure')
            atomic_json(path, value)

        with self.open(writer=writer) as store:
            self.ingest(store)

            def sender(*args, **kwargs):
                calls.append(1)
                return self.sender(*args, **kwargs)

            with self.assertRaises(OSError):
                store.dispatch(WEBHOOK, admit=admitted, now=NOW, sender=sender)
        with self.open() as store:
            store.dispatch(WEBHOOK, admit=admitted, now=NOW + 600, sender=lambda *_a, **_k: self.fail('replayed accepted request'))
            self.assertEqual(store.outbox(['UNCERTAIN'])[0]['code'], 'INTERRUPTED')
        self.assertEqual(calls, [1])

    def test_failure_after_result_replace_keeps_acknowledged_record(self):
        writes = []

        def writer(path, value):
            writes.append(1)
            atomic_json(path, value)
            if len(writes) == 3:
                raise OSError('synthetic directory flush failure')

        with self.open(writer=writer) as store:
            self.ingest(store)
            with self.assertRaises(OSError):
                store.dispatch(WEBHOOK, admit=admitted, now=NOW, sender=self.sender)
        with self.open() as store:
            self.assertEqual(len(store.outbox(['SENT'])), 1)
            store.dispatch(WEBHOOK, admit=admitted, now=NOW + 600, sender=lambda *_a, **_k: self.fail('replayed acknowledged request'))

    def test_claim_write_failure_never_calls_sender(self):
        writes = []

        def writer(path, value):
            writes.append(1)
            atomic_json(path, value)
            if len(writes) == 2:
                raise OSError('synthetic claim flush failure')

        with self.open(writer=writer) as store:
            self.ingest(store)
            with self.assertRaises(OSError):
                store.dispatch(WEBHOOK, admit=admitted, now=NOW, sender=lambda *_a, **_k: self.fail('sent before confirmed claim'))
        with self.open() as store:
            store.dispatch(WEBHOOK, admit=admitted, now=NOW + 600, sender=lambda *_a, **_k: self.fail('replayed uncertain claim'))
            self.assertEqual(len(store.outbox(['UNCERTAIN'])), 1)

    def test_modified_payload_is_refused_without_rewriting_evidence(self):
        with self.open() as store:
            self.ingest(store)
        path = self.directory / 'state.json'
        changed = json.loads(path.read_text())
        changed['outbox'][0]['payload'] = json.dumps({'content': 'unapproved raw content'})
        atomic_json(path, changed)
        original = path.read_bytes()
        with self.assertRaises(OpsError):
            with self.open():
                pass
        self.assertEqual(path.read_bytes(), original)

    def test_rate_limit_uses_fake_clock_and_preserves_attempt_budget(self):
        with self.open() as store:
            self.ingest(store)
            calls = []

            def limited(*_args, **_kwargs):
                calls.append(1)
                return {'delivery': 'PENDING', 'code': 'RATE_LIMITED', 'retry_after': 30}

            store.dispatch(WEBHOOK, admit=admitted, now=NOW, sender=limited)
            store.dispatch(WEBHOOK, admit=admitted, now=NOW + 29, sender=limited)
            self.assertEqual(calls, [1])
            self.assertEqual(store.outbox(['PENDING'])[0]['attempts'], 0)
            self.assertEqual(store.dispatch(WEBHOOK, admit=admitted, now=NOW + 30, sender=self.sender), 1)

    def test_wrong_channel_becomes_terminal_uncertain(self):
        opener = FakeOpener(FakeResponse({'id': MESSAGE, 'channel_id': '4' * 18}))
        with self.open() as store:
            self.ingest(store)
            sender = partial(notify.send, opener=opener)
            self.assertEqual(store.dispatch(WEBHOOK, admit=admitted, now=NOW, sender=sender), 0)
            store.dispatch(WEBHOOK, admit=admitted, now=NOW + 600, sender=sender)
            self.assertEqual(store.outbox(['UNCERTAIN'])[0]['code'], 'CHANNEL_UNCONFIRMED')
        self.assertEqual(len(opener.calls), 2)

    def test_dispatch_admission_defaults_closed(self):
        opener = FakeOpener()
        with self.open() as store:
            self.ingest(store)
            self.assertEqual(store.dispatch(WEBHOOK, now=NOW, sender=partial(notify.send, opener=opener)), 0)
            self.assertEqual(len(store.outbox(['PENDING'])), 1)
        self.assertEqual(opener.calls, [])

    def test_admission_recheck_runs_after_get_and_before_post(self):
        opener = FakeOpener()
        with self.open() as store:
            self.ingest(store)

            def revoked(binding, channel, _payload):
                self.assertEqual((binding, channel), ('development', CHANNEL))
                self.assertEqual([r.get_method() for r, _t in opener.calls], ['GET'])
                return False

            store.dispatch(WEBHOOK, now=NOW, sender=partial(notify.send, opener=opener), admit=revoked)
            self.assertEqual(store.outbox(['FAILED'])[0]['code'], 'ADMISSION_REJECTED')
        self.assertEqual([r.get_method() for r, _t in opener.calls], ['GET'])

    def test_guarded_dispatch_bounds_four_http_requests(self):
        opener = FakeOpener()
        with self.open() as store:
            self.ingest(store)
            self.ingest(store, metadata(2, conclusion='success'))
            self.ingest(store, metadata(3))
            sent = store.dispatch(WEBHOOK, now=NOW, sender=partial(notify.send, opener=opener), admit=admitted)
            self.assertEqual(sent, 2)
            self.assertEqual(len(store.outbox(['PENDING'])), 1)
        self.assertEqual([r.get_method() for r, _t in opener.calls], ['GET', 'POST', 'GET', 'POST'])

    def test_existing_dispatch_default_remains_four_messages(self):
        with self.open() as store:
            for number in range(1, 6):
                self.ingest(store, metadata(number, conclusion='failure' if number % 2 else 'success'))
            calls = []

            def sender(_webhook, _payload):
                calls.append(1)
                return {'delivery': 'SENT', 'code': 'ACKNOWLEDGED', 'message_id': MESSAGE}

            self.assertEqual(notify.dispatch(store, WEBHOOK, NOW, sender=sender), 4)
            self.assertEqual(calls, [1] * 4)
            self.assertEqual(len(store.outbox(['PENDING'])), 1)


class AcknowledgementTests(unittest.TestCase):
    def send(self, opener, **kwargs):
        return notify.send(WEBHOOK, {'content': '합성 검증', 'allowed_mentions': {'parse': ['everyone']}},
                           opener=opener, **kwargs)

    def test_matching_channel_has_bounded_safe_request(self):
        opener = FakeOpener()
        result = self.send(opener, expected_channel_id=CHANNEL)
        self.assertEqual(result['delivery'], 'SENT')
        request, timeout = opener.calls[-1]
        self.assertEqual(timeout, 15)
        self.assertEqual(request.get_method(), 'POST')
        self.assertTrue(request.full_url.endswith('?wait=true'))
        self.assertEqual(json.loads(request.data)['allowed_mentions'], {'parse': []})
        self.assertEqual([r.get_method() for r, _t in opener.calls], ['GET', 'POST'])

    def test_missing_or_wrong_channel_cannot_be_sent(self):
        for value in ({'id': MESSAGE}, {'id': MESSAGE, 'channel_id': '4' * 18}):
            result = self.send(FakeOpener(FakeResponse(value)), expected_channel_id=CHANNEL)
            self.assertEqual(result, {'delivery': 'UNCERTAIN', 'code': 'CHANNEL_UNCONFIRMED'})

    def test_existing_id_only_call_remains_compatible(self):
        opener = FakeOpener(FakeResponse({'id': MESSAGE}))
        result = self.send(opener)
        self.assertEqual(result['delivery'], 'SENT')
        self.assertEqual([r.get_method() for r, _t in opener.calls], ['POST'])

    def test_invalid_binding_is_refused_before_transport(self):
        opener = FakeOpener()
        with self.assertRaises(OpsError):
            self.send(opener, expected_channel_id='invalid')
        self.assertEqual(opener.calls, [])
        self.assertEqual(notify.acknowledge({'id': MESSAGE, 'channel_id': 'invalid'},
                                           expected_channel_id='invalid')['delivery'], 'UNCERTAIN')

    def test_default_transport_keeps_strict_tls_and_blocks_proxies_and_redirects(self):
        opener = FakeOpener()
        with mock.patch.object(notify.urllib.request, 'build_opener', return_value=opener) as build:
            result = notify.send(WEBHOOK, {'content': '합성 검증'}, expected_channel_id=CHANNEL)
        self.assertEqual(result['delivery'], 'SENT')
        proxy, https, redirect = build.call_args.args
        self.assertEqual(proxy.proxies, {})
        self.assertTrue(https._context.check_hostname)
        self.assertEqual(https._context.verify_mode, notify.ssl.CERT_REQUIRED)
        self.assertIsNone(redirect.redirect_request(None, None, None, None, None, None))

    def test_bad_id_json_or_oversized_body_is_uncertain(self):
        for response in (FakeResponse({'id': 'invalid', 'channel_id': CHANNEL}),
                         FakeResponse(raw=b'not json'), FakeResponse(raw=b'x' * 65537)):
            self.assertEqual(self.send(FakeOpener(response), expected_channel_id=CHANNEL)['delivery'], 'UNCERTAIN')

    def test_rate_limit_and_permanent_rejections_use_existing_policy(self):
        error = urllib.error.HTTPError('https://example.invalid/', 429, 'limited', {},
                                       io.BytesIO(b'{"retry_after":12.5}'))
        limited = self.send(FakeOpener(error=error), expected_channel_id=CHANNEL)
        self.assertEqual(limited, {'delivery': 'PENDING', 'code': 'RATE_LIMITED', 'retry_after': 12.5})
        for code in (400, 401, 403, 404):
            error = urllib.error.HTTPError('https://example.invalid/', code, 'rejected', {}, io.BytesIO(b''))
            self.assertEqual(self.send(FakeOpener(error=error), expected_channel_id=CHANNEL)['delivery'], 'FAILED')

    def test_timeout_and_server_error_remain_uncertain(self):
        for error in (TimeoutError(), urllib.error.HTTPError('https://example.invalid/', 503, 'unknown', {}, io.BytesIO(b''))):
            self.assertEqual(self.send(FakeOpener(error=error), expected_channel_id=CHANNEL)['delivery'], 'UNCERTAIN')

    def test_preflight_missing_forged_moved_or_malformed_metadata_never_posts(self):
        responses = [FakeResponse(value) for value in ({}, {'id': '4' * 18, 'channel_id': CHANNEL},
                     {'id': '1' * 18}, {'id': '1' * 18, 'channel_id': '4' * 18})]
        responses += [FakeResponse(raw=b'not json'), FakeResponse(raw=b'x' * 65537)]
        for response in responses:
            opener = FakeOpener(get_response=response)
            result = self.send(opener, expected_channel_id=CHANNEL)
            self.assertEqual(result, {'delivery': 'FAILED', 'code': 'PREFLIGHT_UNCONFIRMED'})
            self.assertEqual([r.get_method() for r, _t in opener.calls], ['GET'])

    def test_preflight_rejection_and_read_failure_are_known_before_post(self):
        for code in (401, 403, 404, 503):
            error = urllib.error.HTTPError('https://example.invalid/', code, 'unavailable', {}, io.BytesIO(b''))
            opener = FakeOpener(get_error=error)
            result = self.send(opener, expected_channel_id=CHANNEL)
            self.assertEqual(result['delivery'], 'PENDING' if code >= 500 else 'FAILED')
            self.assertEqual([r.get_method() for r, _t in opener.calls], ['GET'])
        opener = FakeOpener(get_error=TimeoutError())
        self.assertEqual(self.send(opener, expected_channel_id=CHANNEL),
                         {'delivery': 'PENDING', 'code': 'PREFLIGHT_UNAVAILABLE'})
        self.assertEqual(len(opener.calls), 1)

    def test_fractional_rate_limits_are_preserved_and_invalid_values_rejected(self):
        for stage in ('GET', 'POST'):
            for delay in (0.25, 1.25, True, float('nan'), float('inf'), -1, '1.25', 10 ** 1000):
                error = urllib.error.HTTPError('https://example.invalid/', 429, 'limited', {},
                                               io.BytesIO(json.dumps({'retry_after': delay}).encode()))
                opener = FakeOpener(**({'get_error': error} if stage == 'GET' else {'error': error}))
                result = self.send(opener, expected_channel_id=CHANNEL)
                if type(delay) is float and delay in (0.25, 1.25):
                    self.assertEqual(result['retry_after'], delay)
                else:
                    self.assertEqual(result, {'delivery': 'FAILED', 'code': 'INVALID_RATE_LIMIT'})

    def test_admission_exception_after_preflight_never_posts(self):
        def revoked():
            raise RuntimeError('sensitive source detail')

        opener = FakeOpener()
        result = self.send(opener, expected_channel_id=CHANNEL, before_post=revoked)
        self.assertEqual(result, {'delivery': 'FAILED', 'code': 'ADMISSION_REJECTED'})
        self.assertEqual([r.get_method() for r, _t in opener.calls], ['GET'])

    def test_preflight_refuses_unvalidated_base_url_without_io(self):
        opener = FakeOpener()
        with self.assertRaises(OpsError):
            notify.preflight('https://example.invalid/', CHANNEL, opener)
        self.assertEqual(opener.calls, [])


if __name__ == '__main__':
    unittest.main(verbosity=1)
