#!/usr/bin/env python3
"""Fake urllib transport, request allowlist and cooperative budget tests."""
from __future__ import annotations

from dataclasses import replace
import io
from pathlib import Path
import ssl
import sys
import unittest
from unittest import mock
import urllib.error
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opswatch import workflow_reader as reader, workflow_transport as transport  # noqa: E402
from test_workflow_reader import FakeAPI, selection  # noqa: E402

TOKEN = 'example-opaque-token'


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeResponse:
    status = 200

    def __init__(self, body=b'{}', *, url=None, headers=None, clock=None, advance=0):
        self.body = io.BytesIO(body)
        self.url = url
        self.headers = headers or {}
        self.clock = clock
        self.advance = advance
        self.read_calls = 0
        self.read1_calls = 0
        self.timeouts = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True

    def geturl(self):
        return self.url

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def read1(self, count):
        self.read1_calls += 1
        if self.clock:
            self.clock.now += self.advance
        return self.body.read(count)

    def read(self, count):
        self.read_calls += 1
        return self.read1(count)


class FakeOpener:
    def __init__(self, response=None, error=None, api=None):
        self.response = response or FakeResponse()
        self.error = error
        self.api = api
        self.calls = []

    def open(self, outgoing, timeout):
        self.calls.append((outgoing, timeout))
        if self.error:
            raise self.error
        if self.api:
            headers = {'Authorization': outgoing.get_header('Authorization'),
                       'Accept': outgoing.get_header('Accept'),
                       'X-GitHub-Api-Version': outgoing.get_header('X-github-api-version')}
            result = self.api(reader.Request(outgoing.full_url, headers))
            return FakeResponse(result.body, url=result.effective_url, headers=result.headers)
        if self.response.url is None:
            self.response.url = outgoing.full_url
        return self.response


def request(selected=None, *, path=None, query=None):
    selected = selected or selection()
    path = path or f'/repos/{selected.repository}/actions/workflows/{selected.source.workflow_id}/runs'
    if query is None:
        query = {'branch': selected.branch, 'event': 'push', 'per_page': selected.per_page, 'page': 1}
        if selected.created_after:
            query['created'] = '>=' + selected.created_after
    url = 'https://api.github.com' + path + ('?' + urlencode(query) if query else '')
    return reader.Request(url, {'Authorization': 'Bearer ' + TOKEN, 'Accept': 'application/vnd.github+json',
                                'X-GitHub-Api-Version': '2026-03-10'})


class TransportTests(unittest.TestCase):
    def client(self, opener=None, selected=None, **kwargs):
        self.opener = opener or FakeOpener()
        self.factory = mock.Mock(return_value=self.opener)
        return transport.ActionsTransport(selected or selection(), TOKEN, opener_factory=self.factory, **kwargs)

    def test_client_is_lazy_and_default_reader_authentication_stays_closed(self):
        client = self.client()
        self.factory.assert_not_called()
        result = reader.collect(selection(), transport=client, token_provider=client.token_provider)
        self.assertEqual(result.code, 'SOURCE_UNAUTHENTICATED')
        self.factory.assert_not_called()
        self.assertNotIn(TOKEN, repr(client))

    def test_strict_handlers_get_headers_read1_and_bound_provenance(self):
        client = self.client()
        selected = request()
        response = client(selected)
        proxy, https, redirect = self.factory.call_args.args
        self.assertEqual(proxy.proxies, {})
        self.assertTrue(https._context.check_hostname)
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertIsNone(redirect.redirect_request(None, None, None, None, None, None))
        outgoing, timeout = self.opener.calls[0]
        self.assertEqual(outgoing.get_method(), 'GET')
        self.assertIsNone(outgoing.data)
        self.assertEqual(outgoing.get_header('Authorization'), 'Bearer ' + TOKEN)
        self.assertEqual(outgoing.get_header('X-github-api-version'), '2026-03-10')
        self.assertLessEqual(timeout, 15)
        self.assertGreater(self.opener.response.read1_calls, 0)
        self.assertEqual(self.opener.response.read_calls, 0)
        self.assertTrue(self.opener.response.closed)
        self.assertTrue(client.authenticate_response(selected, response))
        self.assertFalse(client.authenticate_response(selected, response))

    def test_all_three_route_families_are_usable(self):
        for path, query in (
                ('/repos/sample/service/actions/workflows/22/runs', None),
                ('/repos/sample/service/actions/runs/101/attempts/2', {}),
                ('/repos/sample/service/actions/runs/101/attempts/2/jobs', {'per_page': 1, 'page': 1})):
            client = self.client()
            selected = request(path=path, query=query)
            self.assertTrue(client.authenticate_response(selected, client(selected)))

    def test_standalone_origin_route_query_header_and_flags_tampering_is_refused_before_io(self):
        base = request()
        urls = [base.url.replace('https:', 'http:'), base.url.replace('api.github.com', 'example.invalid'),
                base.url.replace('api.github.com', 'api.github.com:443'),
                base.url.replace('api.github.com', 'user@api.github.com'), base.url + '#fragment',
                base.url.replace('/sample/service/', '/sample/other/'),
                base.url.replace('/workflows/22/', '/workflows/99/'),
                base.url.replace('/workflows/22/runs', '/runs/101/logs'),
                base.url.replace('branch=develop&', ''), base.url.replace('branch=develop', 'branch=main'),
                base.url.replace('event=push', 'event=pull_request'), base.url.replace('per_page=1', 'per_page=2'),
                base.url.replace('page=1', 'page=0'), base.url.replace('page=1', 'page=11'), base.url + '&page=1',
                'https://api.github.com/repos/sample/service/actions/runs/101/attempts/1?event=push',
                'https://api.github.com/repos/sample/service/actions/runs/0101/attempts/1',
                'https://api.github.com/repos/sample/service/actions/runs/101/attempts/1/jobs?per_page=1&page=1&event=push']
        altered = [replace(base, url=url) for url in urls]
        altered += [replace(base, method='POST'), replace(base, verify_tls=False), replace(base, use_proxy=True),
                    replace(base, allow_redirects=True), replace(base, timeout_seconds=100),
                    replace(base, timeout_seconds=True), replace(base, max_response_bytes=reader.MAX_BODY + 1),
                    replace(base, headers=dict(base.headers, Cookie='unapproved')),
                    replace(base, headers=dict(base.headers, Host='example.invalid')),
                    replace(base, headers=dict(base.headers, Authorization='Bearer another-token')),
                    replace(base, headers=dict(base.headers, **{'X-GitHub-Api-Version': 'wrong'}))]
        for value in altered:
            client = self.client()
            with self.assertRaises(reader.ReadFailure):
                client(value)
            self.factory.assert_not_called()
            self.assertEqual(self.opener.calls, [])

    def test_response_route_status_and_body_bound_are_checked_before_issuance(self):
        for response in (FakeResponse(url='https://example.invalid/private'), FakeResponse(body=b'12345')):
            client = self.client(FakeOpener(response))
            selected = replace(request(), max_response_bytes=4)
            with self.assertRaises(reader.ReadFailure):
                client(selected)
            self.assertFalse(client.authenticate_response(selected, reader.Response(200, selected.url, {}, b'{}')))
            self.assertTrue(response.closed)
        response = FakeResponse()
        response.status = 403
        client = self.client(FakeOpener(response))
        with self.assertRaises(reader.ReadFailure):
            client(request())
        self.assertEqual(response.read1_calls, 0)

    def test_forged_or_mutated_response_has_no_provenance(self):
        client = self.client(FakeOpener(FakeResponse(headers={'Link': 'original'})))
        selected = request()
        response = client(selected)
        response.headers['Link'] = 'changed'
        self.assertFalse(client.authenticate_response(selected, response))
        client = self.client()
        response = client(selected)
        forged = replace(response, body=b'{"trusted":true}')
        self.assertFalse(client.authenticate_response(selected, forged))

    def test_failures_never_expose_credentials_or_private_routes(self):
        for error in (RuntimeError(TOKEN + ' private/service https://example.invalid/'),
                      urllib.error.HTTPError('https://api.github.com/repos/private/service', 401,
                                             TOKEN, {}, io.BytesIO(TOKEN.encode()))):
            client = self.client(FakeOpener(error=error))
            with self.assertRaises(reader.ReadFailure) as raised:
                client(request())
            self.assertNotIn(TOKEN, str(raised.exception))
            self.assertNotIn('private/service', str(raised.exception))
            self.assertNotIn('https://', str(raised.exception))

    def test_shared_monotonic_budget_prevents_later_request(self):
        clock = Clock()
        client = self.client(clock=clock, total_timeout_seconds=2)
        selected = request()
        response = client(selected)
        self.assertTrue(client.authenticate_response(selected, response))
        clock.now = 2
        with self.assertRaises(reader.ReadFailure) as raised:
            client(selected)
        self.assertEqual(str(raised.exception), 'TRANSPORT_DEADLINE')
        self.assertEqual(len(self.opener.calls), 1)

    def test_response_authentication_after_budget_expiry_is_refused(self):
        clock = Clock()
        client = self.client(clock=clock, total_timeout_seconds=1)
        selected = request()
        response = client(selected)
        clock.now = 2
        self.assertFalse(client.authenticate_response(selected, response))
        self.assertFalse(client.authenticate_response(selected, response))

    def test_failure_during_http_error_close_is_redacted(self):
        error = urllib.error.HTTPError('https://api.github.com/repos/private/service', 403, TOKEN, {}, io.BytesIO(b''))
        original_close = error.close
        client = self.client(FakeOpener(error=error))
        with mock.patch.object(error, 'close', side_effect=RuntimeError(TOKEN + ' private/service')):
            with self.assertRaises(reader.ReadFailure) as raised:
                client(request())
        original_close()
        self.assertEqual(str(raised.exception), 'SOURCE_HTTP_REJECTED')

    def test_expired_setup_does_not_open_and_read_deadline_discards_response(self):
        clock = Clock()
        client = self.client(clock=clock, total_timeout_seconds=1)
        def delayed_factory(*_handlers):
            clock.now = 2
            return self.opener
        client._factory = delayed_factory
        with self.assertRaises(reader.ReadFailure):
            client(request())
        self.assertEqual(self.opener.calls, [])
        clock = Clock()
        raw = FakeResponse(clock=clock, advance=0.6)
        client = self.client(FakeOpener(raw), clock=clock, total_timeout_seconds=1)
        with self.assertRaises(reader.ReadFailure) as raised:
            client(request())
        self.assertEqual(str(raised.exception), 'TRANSPORT_DEADLINE')
        self.assertTrue(raw.closed)
        self.assertLess(raw.timeouts[-1], raw.timeouts[0])

    def test_standalone_request_count_is_bounded(self):
        client = self.client(selected=selection(max_requests=1))
        selected = request()
        response = client(selected)
        self.assertTrue(client.authenticate_response(selected, response))
        with self.assertRaises(reader.ReadFailure) as raised:
            client(selected)
        self.assertEqual(str(raised.exception), 'REQUEST_LIMIT')
        self.assertEqual(len(self.opener.calls), 1)

    def test_fallback_read_checks_deadline_after_blocking_port_returns(self):
        class ReadOnlyResponse(FakeResponse):
            read1 = None

            def read(self, count):
                self.read_calls += 1
                self.clock.now += 2
                return self.body.read(count)

        clock = Clock()
        response = ReadOnlyResponse(clock=clock)
        client = self.client(FakeOpener(response), clock=clock, total_timeout_seconds=1)
        with self.assertRaises(reader.ReadFailure) as raised:
            client(request())
        self.assertEqual(str(raised.exception), 'TRANSPORT_DEADLINE')
        self.assertEqual(response.read_calls, 1)
        self.assertTrue(response.closed)

    def test_reader_composes_with_usable_transport_using_only_fake_opener(self):
        selected = selection()
        api = FakeAPI(selected)
        client = self.client(FakeOpener(api=api), selected)
        result = reader.collect(selected, transport=client, token_provider=client.token_provider,
                                authenticate_response=client.authenticate_response)
        self.assertEqual(result.code, 'COMPLETE')
        self.assertEqual(len(result.batch.runs), 1)
        self.assertTrue(all(request.get_method() == 'GET' for request, _timeout in self.opener.calls))
        self.assertNotIn(TOKEN, repr(result))


if __name__ == '__main__':
    unittest.main(verbosity=1)
