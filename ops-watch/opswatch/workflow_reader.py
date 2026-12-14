"""Optional read-only Actions input port; no HTTP client or credential loader.

Transport must honor the frozen request's TLS/proxy/redirect constraints, and a
separate response-authentication port must establish provenance. JSON claims do
not authenticate a response. Only a complete, stable selected-source batch can
authenticate its exact normalized runs to the durable projection adapter.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import workflow_alerts as alerts

API_VERSION = '2026-03-10'
MAX_BODY = 2 << 20
_ISSUED = object()
FAILURE_CODES = {'SOURCE_INCOMPLETE', 'SELECTION_REJECTED', 'REQUEST_LIMIT', 'SOURCE_HTTP_REJECTED',
                 'RESPONSE_ROUTE_REJECTED', 'RESPONSE_UNAUTHENTICATED', 'PAGINATION_REJECTED',
                 'SOURCE_CHANGED', 'SOURCE_MISMATCH', 'RUN_INCOMPLETE', 'JOBS_INCOMPLETE', 'CREDENTIAL_UNAVAILABLE',
                 'TRANSPORT_REQUEST_REJECTED', 'TRANSPORT_RESPONSE_REJECTED', 'TRANSPORT_DEADLINE', 'TRANSPORT_UNAVAILABLE'}


class ReadFailure(Exception):
    def __init__(self, code):
        self.code = code if code in FAILURE_CODES else 'SOURCE_UNAVAILABLE'
        super().__init__(self.code)


def require(value, code='SOURCE_INCOMPLETE'):
    if not value:
        raise ReadFailure(code)


@dataclass(frozen=True)
class Selection:
    source: alerts.Source
    repository: str = field(repr=False)
    branch: str
    created_after: str | None = None
    per_page: int = 100
    max_pages: int = 10
    max_runs: int = 1000
    max_jobs: int = 1000
    max_requests: int = 256

    def __post_init__(self):
        require(isinstance(self.source, alerts.Source) and isinstance(self.repository, str)
                and alerts.REPOSITORY.fullmatch(self.repository), 'SELECTION_REJECTED')
        require(self.source.public_repository in (None, self.repository), 'SELECTION_REJECTED')
        require(self.branch in ('main', 'develop'), 'SELECTION_REJECTED')
        for value, limit in ((self.per_page, 100), (self.max_pages, 10), (self.max_runs, 1000),
                             (self.max_jobs, 1000), (self.max_requests, 512)):
            require(type(value) is int and 1 <= value <= limit, 'SELECTION_REJECTED')
        if self.created_after is not None:
            require(isinstance(self.created_after, str) and re.fullmatch(
                r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z', self.created_after), 'SELECTION_REJECTED')
            try:
                datetime.strptime(self.created_after, '%Y-%m-%dT%H:%M:%SZ')
            except ValueError:
                raise ReadFailure('SELECTION_REJECTED') from None


@dataclass(frozen=True)
class Request:
    url: str = field(repr=False)
    headers: dict = field(repr=False)
    method: str = 'GET'
    verify_tls: bool = True
    use_proxy: bool = False
    allow_redirects: bool = False
    timeout_seconds: int = 15
    max_response_bytes: int = MAX_BODY


@dataclass(frozen=True)
class Response:
    status: int
    effective_url: str = field(repr=False)
    headers: dict = field(repr=False)
    body: bytes = field(repr=False)


@dataclass(frozen=True)
class VerifiedBatch:
    selection: Selection
    runs: tuple[dict, ...] = field(repr=False)
    _fingerprints: frozenset[str] = field(repr=False)
    _seal: object = field(repr=False)

    def authenticate(self, run):
        try:
            return self._seal is _ISSUED and _fingerprint(run) in self._fingerprints
        except (TypeError, ValueError):
            return False


@dataclass(frozen=True)
class ReadResult:
    code: str
    batch: VerifiedBatch | None = field(default=None, repr=False)


def _fingerprint(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class _Reader:
    def __init__(self, selection, transport, token, authenticate_response):
        self.selection = selection
        self.transport = transport
        self.token = token
        self.authenticate_response = authenticate_response
        self.requests = 0

    def get(self, path, query=None):
        require(self.requests < self.selection.max_requests, 'REQUEST_LIMIT')
        query = query or {}
        url = 'https://api.github.com' + path + ('?' + urlencode(query) if query else '')
        request = Request(url, {'Authorization': 'Bearer ' + self.token,
                               'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': API_VERSION})
        self.requests += 1
        response = self.transport(request)
        require(isinstance(response, Response) and type(response.status) is int and response.status == 200,
                'SOURCE_HTTP_REJECTED')
        require(isinstance(response.effective_url, str) and response.effective_url == url, 'RESPONSE_ROUTE_REJECTED')
        require(self.authenticate_response(request, response) is True, 'RESPONSE_UNAUTHENTICATED')
        require(isinstance(response.body, bytes) and len(response.body) <= MAX_BODY)
        require(isinstance(response.headers, dict))
        headers = {}
        for key, value in response.headers.items():
            require(isinstance(key, str) and isinstance(value, str) and len(value) <= 8192)
            require(key.lower() not in headers)
            headers[key.lower()] = value
        value = json.loads(response.body)
        require(isinstance(value, dict))
        return value, headers

    def link_page(self, url, path, filters):
        parsed = urlsplit(url)
        require(parsed.scheme == 'https' and parsed.netloc == 'api.github.com'
                and parsed.path == path and not parsed.fragment, 'PAGINATION_REJECTED')
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        query = dict(pairs)
        require(len(pairs) == len(query) and set(query) == set(filters) | {'per_page', 'page'}, 'PAGINATION_REJECTED')
        require(all(query[key] == str(value) for key, value in filters.items())
                and query['per_page'] == str(self.selection.per_page), 'PAGINATION_REJECTED')
        page = query['page']
        require(re.fullmatch(r'[1-9][0-9]*', page) is not None and len(page) <= 2, 'PAGINATION_REJECTED')
        number = int(page)
        require(number <= self.selection.max_pages, 'PAGINATION_REJECTED')
        return number

    def links(self, header, path, filters, page, last_page):
        result = {}
        if not header:
            return result
        for part in header.split(','):
            match = re.fullmatch(r'\s*<([^>]+)>;\s*rel="(next|prev|first|last)"\s*', part)
            require(match is not None, 'PAGINATION_REJECTED')
            url, relation = match.groups()
            require(relation not in result, 'PAGINATION_REJECTED')
            number = self.link_page(url, path, filters)
            expected = {'next': page + 1, 'prev': page - 1, 'first': 1, 'last': last_page}[relation]
            require(number == expected, 'PAGINATION_REJECTED')
            result[relation] = number
        return result

    def pages(self, path, filters, key, normalize, limit):
        items, identities, total = [], set(), None
        page = 1
        while True:
            require(page <= self.selection.max_pages, 'PAGINATION_REJECTED')
            body, headers = self.get(path, dict(filters, per_page=self.selection.per_page, page=page))
            count = body.get('total_count')
            require(type(count) is int and 0 <= count <= limit)
            require(total is None or total == count, 'SOURCE_CHANGED')
            total = count
            rows = body.get(key)
            require(isinstance(rows, list) and len(rows) == min(self.selection.per_page, total - len(items)))
            for raw in rows:
                value, item_id = normalize(raw)
                require(item_id not in identities, 'SOURCE_CHANGED')
                identities.add(item_id)
                items.append(value)
            last = max(1, (total + self.selection.per_page - 1) // self.selection.per_page)
            links = self.links(headers.get('link'), path, filters, page, last)
            if len(items) == total:
                require('next' not in links, 'PAGINATION_REJECTED')
                return items
            require(links.get('next') == page + 1, 'SOURCE_INCOMPLETE')
            page += 1

    def run(self, raw):
        require(isinstance(raw, dict))
        source = self.selection.source
        repository = raw.get('repository')
        require(isinstance(repository, dict) and repository.get('id') == source.repository_id
                and type(repository.get('id')) is int
                and repository.get('full_name') == self.selection.repository, 'SOURCE_MISMATCH')
        head = raw.get('head_repository')
        if head is not None:
            require(isinstance(head, dict) and type(head.get('id')) is int
                    and head['id'] == source.repository_id and head.get('full_name') == self.selection.repository,
                    'SOURCE_MISMATCH')
        require(type(raw.get('workflow_id')) is int and raw['workflow_id'] == source.workflow_id, 'SOURCE_MISMATCH')
        require(raw.get('event') == 'push' and raw.get('head_branch') == self.selection.branch, 'SOURCE_MISMATCH')
        value = {'repository_id': source.repository_id, 'workflow_id': source.workflow_id,
                 'run_id': raw.get('id'), 'run_number': raw.get('run_number'), 'run_attempt': raw.get('run_attempt'),
                 'event': 'push', 'ref': 'refs/heads/' + self.selection.branch, 'head_sha': raw.get('head_sha'),
                 'status': raw.get('status'), 'conclusion': raw.get('conclusion'), 'jobs': {}}
        value = alerts.normalize_source(value, source)
        require(value['status'] == 'completed' and value['conclusion'] is not None, 'RUN_INCOMPLETE')
        return value, value['run_id']

    def jobs(self, raw, run):
        require(isinstance(raw, dict) and alerts.positive(raw.get('id')))
        require(type(raw.get('run_id')) is int and raw['run_id'] == run['run_id']
                and type(raw.get('run_attempt')) is int and raw['run_attempt'] == run['run_attempt']
                and raw.get('head_sha') == run['head_sha'], 'SOURCE_MISMATCH')
        name = raw.get('name')
        require(isinstance(name, str) and len(name) <= 256)
        require(raw.get('status') == 'completed' and raw.get('conclusion') in alerts.CONCLUSIONS
                and raw['conclusion'] is not None, 'JOBS_INCOMPLETE')
        return {'id': raw['id'], 'required_job': name if name in self.selection.source.required_jobs else None,
                'status': raw['status'], 'conclusion': raw['conclusion']}, raw['id']

    def collect(self):
        source = self.selection.source
        base = '/repos/' + self.selection.repository + '/actions'
        path = base + f'/workflows/{source.workflow_id}/runs'
        filters = {'branch': self.selection.branch, 'event': 'push'}
        if self.selection.created_after is not None:
            filters['created'] = '>=' + self.selection.created_after
        listed = self.pages(path, filters, 'workflow_runs', self.run, self.selection.max_runs)
        require(all(left['run_number'] > right['run_number'] for left, right in zip(listed, listed[1:])), 'SOURCE_CHANGED')
        result = []
        for listed_run in listed:
            attempt = base + f"/runs/{listed_run['run_id']}/attempts/{listed_run['run_attempt']}"
            exact, _headers = self.get(attempt)
            exact, _identity = self.run(exact)
            require(exact == listed_run, 'SOURCE_CHANGED')
            job_path = attempt + '/jobs'
            normalize = lambda raw: self.jobs(raw, exact)
            jobs = self.pages(job_path, {}, 'jobs', normalize, self.selection.max_jobs)
            require(jobs == self.pages(job_path, {}, 'jobs', normalize, self.selection.max_jobs), 'SOURCE_CHANGED')
            again, _headers = self.get(attempt)
            require(self.run(again)[0] == exact, 'SOURCE_CHANGED')
            required = {job['required_job']: {'status': job['status'], 'conclusion': job['conclusion']}
                        for job in jobs if job['required_job'] is not None}
            require(set(required) == set(source.required_jobs)
                    and len([job for job in jobs if job['required_job'] is not None]) == len(required), 'JOBS_INCOMPLETE')
            result.append(dict(exact, jobs=required))
        require(listed == self.pages(path, filters, 'workflow_runs', self.run, self.selection.max_runs), 'SOURCE_CHANGED')
        normalized = tuple(sorted(result, key=lambda run: (run['run_number'], run['run_attempt'])))
        return VerifiedBatch(self.selection, deepcopy(normalized),
                             frozenset(_fingerprint(run) for run in normalized), _ISSUED)


def collect(selection, *, transport=None, token_provider=None, authenticate_response=None):
    """No default ports: this library cannot perform a real request by itself."""
    if not isinstance(selection, Selection):
        return ReadResult('SELECTION_REJECTED')
    if not all(callable(port) for port in (transport, token_provider, authenticate_response)):
        return ReadResult('SOURCE_UNAUTHENTICATED')
    try:
        token = token_provider()
        require(isinstance(token, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,512}', token), 'CREDENTIAL_UNAVAILABLE')
        return ReadResult('COMPLETE', _Reader(selection, transport, token, authenticate_response).collect())
    except ReadFailure as error:
        return ReadResult(error.code)
    except Exception:
        # Error strings can contain private routes, bearer values or response bodies.
        return ReadResult('SOURCE_UNAVAILABLE')


def apply_batch(store, batch, *, now):
    """Commit one selected source, never partial progress from an incomplete read."""
    if not isinstance(batch, VerifiedBatch) or batch._seal is not _ISSUED:
        return alerts.Projection(deepcopy(store.state), 'BATCH_UNAUTHENTICATED')
    try:
        require(isinstance(batch.selection, Selection))
        selected = store.policy.source(batch.selection.source.repository_id, batch.selection.source.workflow_id)
        require(selected == batch.selection.source and type(batch.runs) is tuple)
        require(len(batch.runs) == len(batch._fingerprints)
                and frozenset(_fingerprint(run) for run in batch.runs) == batch._fingerprints
                and tuple(batch.runs) == tuple(sorted(batch.runs, key=lambda run: (run['run_number'], run['run_attempt'])))
                and all(run.get('repository_id') == selected.repository_id and run.get('workflow_id') == selected.workflow_id
                        and run.get('ref') == 'refs/heads/' + batch.selection.branch for run in batch.runs))
    except Exception:
        return alerts.Projection(deepcopy(store.state), 'BATCH_UNAUTHENTICATED')
    return store.ingest_batch(batch.runs, now=now, authenticate=batch.authenticate)
