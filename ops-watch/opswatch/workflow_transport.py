"""Explicit, lazy HTTPS GET transport for one selected Actions collection.

No credential loader, invocation, registration or retry is provided. The shared
monotonic budget is checked between setup/open/read operations; socket timeouts
and bounded read1 limit blocking where supported, not arbitrary DNS or OS stalls.
"""
from __future__ import annotations

import hashlib
import math
import re
import ssl
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlsplit

from . import notify, workflow_reader as reader


def require(value, code='TRANSPORT_REQUEST_REJECTED'):
    if not value:
        raise reader.ReadFailure(code)


class ActionsTransport:
    """A caller-owned transport and a bound response-provenance port."""

    def __init__(self, selection, credential, *, opener_factory=None, clock=time.monotonic,
                 total_timeout_seconds=30):
        require(isinstance(selection, reader.Selection))
        require(isinstance(credential, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,512}', credential),
                'CREDENTIAL_UNAVAILABLE')
        require(type(total_timeout_seconds) in (int, float) and 0 < total_timeout_seconds <= 300
                and math.isfinite(total_timeout_seconds))
        require(callable(clock) and (opener_factory is None or callable(opener_factory)))
        self.selection = selection
        self._credential = credential
        self._factory = opener_factory
        self._clock = clock
        self._total = total_timeout_seconds
        self._deadline = None
        self._opener = None
        self._issued = None
        self._requests = 0

    def token_provider(self):
        return self._credential

    def _remaining(self):
        remaining = self._deadline - self._clock()
        require(math.isfinite(remaining) and remaining > 0, 'TRANSPORT_DEADLINE')
        return remaining

    def _validate(self, request):
        require(isinstance(request, reader.Request) and request.method == 'GET'
                and request.verify_tls is True and request.use_proxy is False and request.allow_redirects is False)
        require(type(request.timeout_seconds) in (int, float) and 0 < request.timeout_seconds <= 15
                and math.isfinite(request.timeout_seconds))
        require(type(request.max_response_bytes) is int and 0 < request.max_response_bytes <= reader.MAX_BODY)
        expected = {'Authorization': 'Bearer ' + self._credential, 'Accept': 'application/vnd.github+json',
                    'X-GitHub-Api-Version': reader.API_VERSION}
        require(isinstance(request.headers, dict) and request.headers == expected)
        require(isinstance(request.url, str) and len(request.url) <= 2048)
        parsed = urlsplit(request.url)
        require(parsed.scheme == 'https' and parsed.netloc == 'api.github.com' and not parsed.fragment)
        base = '/repos/' + self.selection.repository + '/actions'
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        query = dict(pairs)
        require(len(pairs) == len(query))
        if parsed.path == base + f'/workflows/{self.selection.source.workflow_id}/runs':
            filters = {'branch': self.selection.branch, 'event': 'push'}
            if self.selection.created_after is not None:
                filters['created'] = '>=' + self.selection.created_after
            require(set(query) == set(filters) | {'per_page', 'page'}
                    and all(query[key] == value for key, value in filters.items()))
        else:
            suffix = parsed.path.removeprefix(base)
            match = re.fullmatch(r'/runs/([1-9][0-9]{0,18})/attempts/([1-9][0-9]{0,18})(/jobs)?', suffix)
            require(parsed.path.startswith(base) and match is not None)
            require(all(0 < int(value) < 2 ** 63 for value in match.groups()[:2]))
            if match.group(3) is None:
                require(not query and not parsed.query)
                return
            require(set(query) == {'per_page', 'page'})
        require(query['per_page'] == str(self.selection.per_page)
                and re.fullmatch(r'[1-9][0-9]?', query['page']) is not None
                and int(query['page']) <= self.selection.max_pages)

    @staticmethod
    def _response_signature(response):
        return (response.status, response.effective_url, tuple(sorted(response.headers.items())),
                hashlib.sha256(response.body).digest())

    def authenticate_response(self, request, response):
        issued, self._issued = self._issued, None
        if issued is None or request is not issued[0] or response is not issued[1]:
            return False
        try:
            self._remaining()
            self._validate(request)
            return self._response_signature(response) == issued[2]
        except Exception:
            return False

    def _read(self, response, request):
        read = getattr(response, 'read1', None)
        read = read if callable(read) else response.read
        chunks, size = [], 0
        while True:
            remaining = min(request.timeout_seconds, self._remaining())
            setter = getattr(response, 'settimeout', None)
            if not callable(setter):
                sock = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
                setter = getattr(sock, 'settimeout', None)
            if callable(setter):
                setter(remaining)
            chunk = read(min(65536, request.max_response_bytes + 1 - size))
            self._remaining()
            require(isinstance(chunk, bytes), 'TRANSPORT_RESPONSE_REJECTED')
            size += len(chunk)
            require(size <= request.max_response_bytes, 'TRANSPORT_RESPONSE_REJECTED')
            if not chunk:
                return b''.join(chunks)
            chunks.append(chunk)

    def __call__(self, request):
        try:
            self._validate(request)
            require(self._issued is None and self._requests < self.selection.max_requests, 'REQUEST_LIMIT')
            if self._deadline is None:
                self._deadline = self._clock() + self._total
            self._remaining()
            if self._opener is None:
                factory = self._factory or urllib.request.build_opener
                self._opener = factory(urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPSHandler(context=ssl.create_default_context()), notify._NoRedirect())
            timeout = min(request.timeout_seconds, self._remaining())
            outgoing = urllib.request.Request(request.url, method='GET', headers=dict(
                request.headers, **{'User-Agent': 'PickleWorkflowReader/1'}))
            self._requests += 1
            with self._opener.open(outgoing, timeout=timeout) as raw:
                self._remaining()
                require(type(raw.status) is int and raw.status == 200, 'SOURCE_HTTP_REJECTED')
                require(raw.geturl() == request.url, 'RESPONSE_ROUTE_REJECTED')
                headers = {}
                for key, value in raw.headers.items():
                    if isinstance(key, str) and key.lower() == 'link':
                        require('Link' not in headers and isinstance(value, str) and len(value) <= 8192,
                                'TRANSPORT_RESPONSE_REJECTED')
                        headers['Link'] = value
                response = reader.Response(raw.status, request.url, headers, self._read(raw, request))
            self._remaining()
            self._issued = (request, response, self._response_signature(response))
            return response
        except urllib.error.HTTPError as error:
            try:
                error.close()
            except Exception:
                pass
            raise reader.ReadFailure('SOURCE_HTTP_REJECTED') from None
        except reader.ReadFailure as error:
            raise reader.ReadFailure(error.code) from None
        except Exception:
            # Network errors can include bearer values, private routes and bodies.
            raise reader.ReadFailure('TRANSPORT_UNAVAILABLE') from None
