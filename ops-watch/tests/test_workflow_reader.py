#!/usr/bin/env python3
"""Fake Actions responses and atomic selected-source projection tests."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opswatch import workflow_alerts as alerts, workflow_reader as reader  # noqa: E402
from opswatch.util import atomic_json  # noqa: E402


def selection(**changes):
    values = dict(source=alerts.Source(11, 22, '예시 서비스', 'sample/service'),
                  repository='sample/service', branch='develop', per_page=1)
    values.update(changes)
    return reader.Selection(**values)


def api_run(selected, number, conclusion='success', attempt=1):
    return {'id': 100 + number, 'run_number': number, 'run_attempt': attempt,
            'workflow_id': selected.source.workflow_id, 'repository': {
                'id': selected.source.repository_id, 'full_name': selected.repository},
            'head_branch': selected.branch, 'head_sha': 'a' * 40, 'event': 'push',
            'status': 'completed', 'conclusion': conclusion,
            'jobs_url': 'https://example.invalid/untrusted-jobs', 'logs_url': 'https://example.invalid/logs',
            'display_title': 'untrusted title', 'actor': {'name': 'untrusted actor'}}


class FakeAPI:
    def __init__(self, selected=None, runs=None, extra_job=False, fault=None):
        self.selected = selected or selection()
        self.runs = deepcopy(runs if runs is not None else [api_run(self.selected, 1, 'failure')])
        self.extra_job = extra_job
        self.fault = fault
        self.calls = []
        self.issued = set()
        self.responses = []
        self.counts = {}
        self.status = 200
        self.effective = None

    def authenticate(self, request, response):
        return id(response) in self.issued and response.effective_url == request.url

    def __call__(self, request):
        self.calls.append(request)
        parsed = urlsplit(request.url)
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        page = int(query.get('page', '1'))
        per_page = int(query.get('per_page', '1'))
        key = (parsed.path, page)
        self.counts[key] = self.counts.get(key, 0) + 1
        headers = {}
        if '/workflows/' in parsed.path:
            rows, collection = deepcopy(self.runs), 'workflow_runs'
        else:
            match = re.search(r'/runs/([0-9]+)/attempts/([0-9]+)(/jobs)?$', parsed.path)
            if match is None:
                raise AssertionError('unexpected route')
            run_id, _attempt, jobs = match.groups()
            run = next(row for row in self.runs if row['id'] == int(run_id))
            if not jobs:
                body = deepcopy(run)
                return self.respond(request, body, headers)
            rows = [{'id': run['id'] * 10, 'run_id': run['id'], 'run_attempt': run['run_attempt'],
                     'head_sha': run['head_sha'], 'name': 'verify', 'status': 'completed',
                     'conclusion': run['conclusion'], 'steps': [{'name': 'raw details omitted'}]}]
            if self.extra_job:
                rows.append(dict(rows[0], id=run['id'] * 10 + 1, name='unselected job', conclusion='success'))
            collection = 'jobs'
        body = {'total_count': len(rows), collection: rows[(page - 1) * per_page:page * per_page]}
        if page * per_page < len(rows):
            next_query = dict(query, page=page + 1)
            headers['Link'] = '<https://api.github.com' + parsed.path + '?' + urlencode(next_query) + '>; rel="next"'
        return self.respond(request, body, headers)

    def respond(self, request, body, headers):
        if self.fault:
            self.fault(request, body, headers)
        response = reader.Response(self.status, self.effective or request.url, headers, json.dumps(body).encode())
        self.issued.add(id(response))
        self.responses.append(response)
        return response


def collect(api, **changes):
    ports = dict(transport=api, token_provider=lambda: 'example-opaque-token', authenticate_response=api.authenticate)
    ports.update(changes)
    return reader.collect(api.selected, **ports)


class ReaderTests(unittest.TestCase):
    def test_default_ports_are_closed_and_raw_trust_does_not_authenticate(self):
        self.assertEqual(reader.collect(selection()).code, 'SOURCE_UNAUTHENTICATED')
        api = FakeAPI(fault=lambda _r, body, _h: body.update(trusted=True))
        self.assertEqual(collect(api, authenticate_response=None).code, 'SOURCE_UNAUTHENTICATED')
        self.assertEqual(api.calls, [])
        self.assertEqual(collect(api, authenticate_response=lambda *_a: False).code, 'RESPONSE_UNAUTHENTICATED')

    def test_complete_batch_uses_only_fixed_get_routes_and_safe_headers(self):
        api = FakeAPI()
        result = collect(api)
        self.assertEqual(result.code, 'COMPLETE')
        self.assertEqual(len(result.batch.runs), 1)
        run = result.batch.runs[0]
        self.assertEqual(set(run), alerts.RUN_FIELDS)
        self.assertNotIn('untrusted', json.dumps(run))
        self.assertNotIn('https://', json.dumps(run))
        for request in api.calls:
            self.assertEqual(request.method, 'GET')
            self.assertTrue(request.verify_tls)
            self.assertFalse(request.use_proxy or request.allow_redirects)
            self.assertEqual(request.max_response_bytes, 2 << 20)
            self.assertEqual(urlsplit(request.url).netloc, 'api.github.com')
            self.assertEqual(request.headers['X-GitHub-Api-Version'], '2026-03-10')
            self.assertEqual(request.headers['Accept'], 'application/vnd.github+json')
            self.assertEqual(request.headers['Authorization'], 'Bearer example-opaque-token')
            self.assertNotIn('example-opaque-token', repr(request))
            self.assertNotIn('sample/service', repr(request))
        self.assertTrue(result.batch.authenticate(deepcopy(run)))
        changed = dict(run, run_id=999)
        self.assertFalse(result.batch.authenticate(changed))

    def test_multipage_runs_and_jobs_are_complete_and_stable(self):
        selected = selection()
        api = FakeAPI(selected, [api_run(selected, 2), api_run(selected, 1, 'failure')], extra_job=True)
        result = collect(api)
        self.assertEqual(result.code, 'COMPLETE')
        self.assertEqual([run['run_number'] for run in result.batch.runs], [1, 2])
        self.assertTrue(any('page=2' in request.url for request in api.calls))
        self.assertEqual(set(result.batch.runs[0]['jobs']), {'verify'})
        self.assertNotIn('unselected job', repr(result.batch.runs))

    def test_rerun_uses_only_exact_attempt_and_jobs(self):
        selected = selection()
        api = FakeAPI(selected, [api_run(selected, 1, attempt=3)])
        self.assertEqual(collect(api).code, 'COMPLETE')
        exact = [request.url for request in api.calls if '/attempts/' in request.url]
        self.assertTrue(exact and all('/attempts/3' in url for url in exact))

    def test_optional_created_filter_remains_on_every_run_page(self):
        selected = selection(created_after='2026-01-01T00:00:00Z')
        api = FakeAPI(selected, [api_run(selected, 2), api_run(selected, 1)])
        self.assertEqual(collect(api).code, 'COMPLETE')
        for request in api.calls:
            if '/workflows/' in request.url:
                query = parse_qs(urlsplit(request.url).query)
                self.assertEqual(query['created'], ['>=2026-01-01T00:00:00Z'])

    def test_repository_dots_are_supported_without_dot_segment_escape(self):
        selected = selection(source=alerts.Source(11, 22, '예시', 'sample/service.tools'),
                             repository='sample/service.tools')
        self.assertEqual(collect(FakeAPI(selected)).code, 'COMPLETE')
        for name in ('sample/.', 'sample/..', 'sample/../other'):
            with self.assertRaises(alerts.OpsError):
                alerts.Source(11, 22, '예시', name)

    def test_source_id_workflow_branch_sha_and_attempt_mismatches_hold(self):
        for field, value in (('workflow_id', 99), ('head_branch', 'main'), ('event', 'pull_request'),
                             ('head_sha', 'invalid'), ('run_id', True)):
            def fault(_request, body, _headers, key=field, changed=value):
                if 'workflow_runs' in body:
                    body['workflow_runs'][0]['id' if key == 'run_id' else key] = changed
            self.assertIsNone(collect(FakeAPI(fault=fault)).batch)
        for changed in ({'id': 99}, {'id': True}, {'id': 11, 'full_name': 'other/service'}):
            def fault(_request, body, _headers, value=changed):
                if 'workflow_runs' in body:
                    body['workflow_runs'][0]['repository'] = value
            self.assertEqual(collect(FakeAPI(fault=fault)).code, 'SOURCE_MISMATCH')
        def changed_attempt(request, body, _headers):
            if '/attempts/' in request.url and '/jobs' not in request.url:
                body['run_attempt'] = 2
        self.assertEqual(collect(FakeAPI(fault=changed_attempt)).code, 'SOURCE_CHANGED')
        def forked_head(_request, body, _headers):
            if 'workflow_runs' in body:
                body['workflow_runs'][0]['head_repository'] = {'id': 99, 'full_name': 'fork/service'}
        self.assertEqual(collect(FakeAPI(fault=forked_head)).code, 'SOURCE_MISMATCH')

    def test_wrong_attempt_job_and_missing_required_job_hold(self):
        for changed in ({'run_attempt': 2}, {'run_id': 999}, {'head_sha': 'b' * 40},
                        {'name': 'unselected'}, {'status': 'in_progress', 'conclusion': None}):
            def fault(_request, body, _headers, value=changed):
                if 'jobs' in body:
                    body['jobs'][0].update(value)
            self.assertIsNone(collect(FakeAPI(fault=fault)).batch)

    def test_incomplete_run_is_not_a_healthy_batch(self):
        def fault(_request, body, _headers):
            if 'workflow_runs' in body:
                body['workflow_runs'][0].update(status='in_progress', conclusion=None)
        self.assertEqual(collect(FakeAPI(fault=fault)).code, 'RUN_INCOMPLETE')

    def test_second_run_page_failure_or_truncation_has_no_batch(self):
        selected = selection()
        runs = [api_run(selected, 2), api_run(selected, 1)]
        for mode in ('route', 'truncated', 'missing-next', 'count'):
            def fault(request, body, headers, selected_mode=mode):
                if '/workflows/' not in request.url:
                    return
                page = parse_qs(urlsplit(request.url).query)['page'][0]
                if page == '2':
                    if selected_mode == 'route':
                        raise RuntimeError('opaque secret source route')
                    if selected_mode == 'truncated':
                        body['workflow_runs'] = []
                    if selected_mode == 'count':
                        body['total_count'] += 1
                if selected_mode == 'missing-next':
                    headers.clear()
            self.assertIsNone(collect(FakeAPI(selected, runs, fault=fault)).batch)

    def test_link_loop_jump_offhost_path_and_filter_changes_are_never_followed(self):
        selected = selection()
        runs = [api_run(selected, 2), api_run(selected, 1)]
        for mode in ('loop', 'reverse', 'jump', 'host', 'path', 'filter', 'duplicate-query'):
            def fault(_request, body, headers, selected_mode=mode):
                if 'workflow_runs' not in body or 'Link' not in headers:
                    return
                link = headers['Link']
                substitutions = {'loop': ('page=2', 'page=1'), 'reverse': ('page=2', 'page=0'),
                                 'jump': ('page=2', 'page=3'), 'host': ('api.github.com', 'example.invalid'),
                                 'path': ('/workflows/22/', '/workflows/99/'),
                                 'filter': ('branch=develop&', ''),
                                 'duplicate-query': ('page=2', 'page=2&page=2')}
                headers['Link'] = link.replace(*substitutions[selected_mode])
            api = FakeAPI(selected, runs, fault=fault)
            self.assertEqual(collect(api).code, 'PAGINATION_REJECTED')
            self.assertEqual(len(api.calls), 1)

    def test_jobs_second_page_failure_duplicate_and_count_shift_hold(self):
        for mode in ('failure', 'duplicate', 'count'):
            def fault(request, body, _headers, selected_mode=mode):
                if '/jobs' in request.url and 'page=2' in request.url:
                    if selected_mode == 'failure':
                        raise RuntimeError('fake route unavailable')
                    if selected_mode == 'duplicate':
                        body['jobs'][0]['id'] -= 1
                    if selected_mode == 'count':
                        body['total_count'] += 1
            self.assertIsNone(collect(FakeAPI(extra_job=True, fault=fault)).batch)

    def test_list_reordering_duplicates_and_races_hold(self):
        selected = selection(per_page=2)
        runs = [api_run(selected, 2), api_run(selected, 1)]
        for mode in ('order', 'duplicate', 'race'):
            seen = []
            def fault(_request, body, _headers, selected_mode=mode):
                if 'workflow_runs' not in body:
                    return
                seen.append(1)
                if selected_mode == 'order':
                    body['workflow_runs'].reverse()
                elif selected_mode == 'duplicate':
                    body['workflow_runs'][1] = deepcopy(body['workflow_runs'][0])
                elif len(seen) > 1:
                    body['workflow_runs'][0]['run_attempt'] += 1
            self.assertIsNone(collect(FakeAPI(selected, runs, fault=fault)).batch)

    def test_limits_http_errors_effective_route_and_error_redaction(self):
        for status in (401, 403, 500):
            api = FakeAPI()
            api.status = status
            result = collect(api)
            self.assertEqual(result.code, 'SOURCE_HTTP_REJECTED')
        api = FakeAPI()
        api.effective = 'https://example.invalid/private'
        self.assertEqual(collect(api).code, 'RESPONSE_ROUTE_REJECTED')
        self.assertEqual(collect(FakeAPI(selection(max_requests=1))).code, 'REQUEST_LIMIT')
        selected = selection(max_pages=1)
        self.assertIsNone(collect(FakeAPI(selected, [api_run(selected, 2), api_run(selected, 1)])).batch)
        def failure(_request):
            raise reader.ReadFailure('example-opaque-token private/service https://example.invalid/')
        result = collect(FakeAPI(), transport=failure)
        self.assertEqual(result.code, 'SOURCE_UNAVAILABLE')
        self.assertNotIn('token', repr(result))
        self.assertNotIn('private', repr(result))

    def test_late_response_authentication_failure_and_provider_error_are_closed(self):
        api = FakeAPI()
        seen = []
        def authenticate(request, response):
            seen.append(1)
            return len(seen) < 3 and api.authenticate(request, response)
        self.assertEqual(collect(api, authenticate_response=authenticate).code, 'RESPONSE_UNAUTHENTICATED')
        def unavailable():
            raise RuntimeError('example-opaque-token private/service')
        result = collect(FakeAPI(), token_provider=unavailable)
        self.assertEqual(result.code, 'SOURCE_UNAVAILABLE')
        self.assertNotIn('token', repr(result))


class AtomicBatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / 'delivery'
        self.selected = selection()
        self.policy = alerts.Policy('development', '2' * 18, (self.selected.source,))

    def test_complete_batch_projects_all_events_in_one_snapshot(self):
        api = FakeAPI(self.selected, [api_run(self.selected, 3), api_run(self.selected, 2, 'failure'),
                                     api_run(self.selected, 1)])
        batch = collect(api).batch
        writes = []
        def writer(path, state):
            writes.append(deepcopy(state))
            atomic_json(path, state)
        with alerts.JsonState(self.directory, self.policy, writer=writer) as store:
            self.assertEqual(reader.apply_batch(store, batch, now=1000).code, 'BATCH_APPLIED')
            self.assertEqual([row['kind'] for row in store.state['outbox']], ['FAILED', 'RECOVERED'])
            self.assertEqual(reader.apply_batch(store, batch, now=1001).code, 'BATCH_UNCHANGED')
        self.assertEqual(len(writes), 1)
        self.assertEqual(next(iter(writes[0]['streams'].values()))['run']['run_number'], 3)

    def test_failed_read_or_forged_batch_leaves_cursor_outbox_and_file_unchanged(self):
        initial = collect(FakeAPI()).batch
        with alerts.JsonState(self.directory, self.policy) as store:
            reader.apply_batch(store, initial, now=1000)
            before = deepcopy(store.state)
            raw = (self.directory / 'state.json').read_bytes()
            for batch in (None, {'trusted': True}, replace(initial, _seal=object()),
                          replace(initial, runs=(dict(initial.runs[0], run_id=999),))):
                self.assertEqual(reader.apply_batch(store, batch, now=1001).code, 'BATCH_UNAUTHENTICATED')
                self.assertEqual(store.state, before)
                self.assertEqual((self.directory / 'state.json').read_bytes(), raw)
            api = FakeAPI(self.selected, [api_run(self.selected, 3), api_run(self.selected, 2)],
                          fault=lambda request, _b, _h: (_ for _ in ()).throw(RuntimeError())
                          if '/workflows/' in request.url and 'page=2' in request.url else None)
            result = collect(api)
            self.assertIsNone(result.batch)
            reader.apply_batch(store, result.batch, now=1001)
            self.assertEqual(store.state, before)
            self.assertEqual((self.directory / 'state.json').read_bytes(), raw)

    def test_mixed_raw_runs_or_capacity_hold_do_not_partially_commit(self):
        batch = collect(FakeAPI()).batch
        with alerts.JsonState(self.directory, self.policy) as store:
            run = deepcopy(batch.runs[0])
            forged = dict(run, run_id=999, run_number=2)
            self.assertEqual(store.ingest_batch([run, forged], now=1000,
                                               authenticate=batch.authenticate).code, 'BATCH_HELD')
            self.assertEqual(store.state, alerts.new_state(self.policy))
            self.assertFalse((self.directory / 'state.json').exists())
        limited = replace(self.policy, max_outbox=1)
        batch = collect(FakeAPI(self.selected, [api_run(self.selected, 2), api_run(self.selected, 1, 'failure')])).batch
        with alerts.JsonState(self.directory, limited) as store:
            self.assertEqual(reader.apply_batch(store, batch, now=1000).code, 'BATCH_HELD')
            self.assertEqual(store.state, alerts.new_state(limited))

    def test_one_selected_source_failure_does_not_block_another_source(self):
        other = selection(source=alerts.Source(33, 44, '다른 서비스', 'sample/other'), repository='sample/other')
        policy = replace(self.policy, sources=(self.selected.source, other.source))
        failed_api = FakeAPI()
        failed_api.status = 403
        failed = collect(failed_api)
        complete = collect(FakeAPI(other))
        with alerts.JsonState(self.directory, policy) as store:
            self.assertEqual(reader.apply_batch(store, failed.batch, now=1000).code, 'BATCH_UNAUTHENTICATED')
            self.assertEqual(reader.apply_batch(store, complete.batch, now=1000).code, 'BATCH_APPLIED')
            self.assertEqual(len(store.state['outbox']), 1)
            self.assertEqual(store.state['outbox'][0]['run']['repository_id'], 33)

    def test_batch_write_failure_has_no_partial_cursor_or_enqueue(self):
        batch = collect(FakeAPI(self.selected, [api_run(self.selected, 2), api_run(self.selected, 1, 'failure')])).batch
        writes = []
        def failing(_path, state):
            writes.append(deepcopy(state))
            raise OSError('synthetic batch write failure')
        with alerts.JsonState(self.directory, self.policy, writer=failing) as store:
            original = deepcopy(store.state)
            with self.assertRaises(OSError):
                reader.apply_batch(store, batch, now=1000)
            self.assertEqual(store.state, original)
            self.assertFalse((self.directory / 'state.json').exists())
        self.assertEqual(len(writes), 1)
        self.assertEqual(len(writes[0]['outbox']), 2)

    def test_empty_window_does_not_recover_or_clear_existing_failure(self):
        initial = collect(FakeAPI()).batch
        empty = collect(FakeAPI(runs=[])).batch
        with alerts.JsonState(self.directory, self.policy) as store:
            reader.apply_batch(store, initial, now=1000)
            before = deepcopy(store.state)
            raw = (self.directory / 'state.json').read_bytes()
            self.assertEqual(reader.apply_batch(store, empty, now=1001).code, 'BATCH_UNCHANGED')
            self.assertEqual(store.state, before)
            self.assertEqual((self.directory / 'state.json').read_bytes(), raw)


if __name__ == '__main__':
    unittest.main(verbosity=1)
