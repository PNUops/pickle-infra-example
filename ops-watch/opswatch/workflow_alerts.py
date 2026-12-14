"""Offline CI projection and a separate durable delivery adapter.

No collector, secret loader or entry point is registered here. The authentication
port must be supplied by a caller that independently establishes input provenance;
JSON shape and fields claiming trust are never authentication. Transport is also
an explicit port. A channel acknowledgement checks the response after submission,
not the permission to submit or the absence of an earlier wrong-destination post.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from . import notify
from .util import OpsError, atomic_json

HEX40 = re.compile(r'[0-9a-f]{40}\Z')
SNOWFLAKE = re.compile(r'[0-9]{16,22}\Z')
LABEL = re.compile(r'[가-힣A-Za-z0-9 ()_-]{1,48}\Z')
SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,47}\Z')
REPOSITORY = re.compile(r'[A-Za-z0-9_-]{1,64}/(?!\.{1,2}\Z)[A-Za-z0-9_.-]{1,100}\Z')
JOB = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
STATUSES = {'queued', 'in_progress', 'completed'}
CONCLUSIONS = {None, 'success', 'failure', 'timed_out', 'cancelled', 'skipped', 'neutral', 'action_required', 'stale'}
DELIVERIES = {'PENDING', 'ATTEMPTED', 'SENT', 'UNCERTAIN', 'FAILED'}
CODES = {None, 'ACKNOWLEDGED', 'NO_MESSAGE_ID', 'CHANNEL_UNCONFIRMED', 'INVALID_SUCCESS',
         'RATE_LIMITED', 'INVALID_RATE_LIMIT', 'REJECTED', 'HTTP_UNCONFIRMED',
         'PREFLIGHT_UNCONFIRMED', 'PREFLIGHT_UNAVAILABLE', 'ADMISSION_REJECTED',
         'NOT_CONNECTED', 'RESPONSE_UNKNOWN', 'INTERRUPTED', 'SENDER_INTERRUPTED', 'RETRIES_EXHAUSTED'}
RUN_FIELDS = {'repository_id', 'workflow_id', 'run_id', 'run_number', 'run_attempt',
              'event', 'ref', 'status', 'conclusion', 'head_sha', 'jobs'}


def require(value):
    if not value:
        raise OpsError('WORKFLOW_EVIDENCE_INVALID')


def positive(value):
    return type(value) is int and 0 < value < 2 ** 63


def epoch(value):
    require(type(value) in (int, float) and math.isfinite(value) and value >= 0)
    return value


@dataclass(frozen=True)
class Source:
    repository_id: int
    workflow_id: int
    label: str
    public_repository: str | None = None
    required_jobs: tuple[str, ...] = ('verify',)

    def __post_init__(self):
        require(positive(self.repository_id) and positive(self.workflow_id))
        require(isinstance(self.label, str) and LABEL.fullmatch(self.label))
        require(self.public_repository is None or (
            isinstance(self.public_repository, str) and REPOSITORY.fullmatch(self.public_repository)))
        require(type(self.required_jobs) is tuple and 0 < len(self.required_jobs) <= 32)
        require(all(isinstance(job, str) and JOB.fullmatch(job) for job in self.required_jobs))
        require(len(set(self.required_jobs)) == len(self.required_jobs))


@dataclass(frozen=True)
class Policy:
    binding_id: str
    channel_id: str
    sources: tuple[Source, ...]
    max_outbox: int = 256
    max_streams: int = 64
    max_bytes: int = 1 << 20

    def __post_init__(self):
        require(isinstance(self.binding_id, str) and SLUG.fullmatch(self.binding_id))
        require(isinstance(self.channel_id, str) and SNOWFLAKE.fullmatch(self.channel_id))
        require(type(self.sources) is tuple and 0 < len(self.sources) <= 32)
        require(all(isinstance(source, Source) for source in self.sources))
        require(len({(s.repository_id, s.workflow_id) for s in self.sources}) == len(self.sources))
        require(type(self.max_outbox) is int and 0 < self.max_outbox <= 4096)
        require(type(self.max_streams) is int and 0 < self.max_streams <= 128)
        require(type(self.max_bytes) is int and 1024 <= self.max_bytes <= 8 << 20)

    def source(self, repository_id, workflow_id):
        for source in self.sources:
            if (source.repository_id, source.workflow_id) == (repository_id, workflow_id):
                return source
        raise OpsError('WORKFLOW_SOURCE_NOT_SELECTED')

    def fingerprint(self):
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


def normalize(raw, policy):
    """Accept only selected metadata; discard no field that might carry a secret."""
    require(isinstance(raw, dict) and set(raw) == RUN_FIELDS)
    require(all(positive(raw[key]) for key in (
        'repository_id', 'workflow_id', 'run_id', 'run_number', 'run_attempt')))
    source = policy.source(raw['repository_id'], raw['workflow_id'])
    return normalize_source(raw, source)


def normalize_source(raw, source):
    """Share strict metadata checks without coupling a reader to a destination."""
    require(isinstance(source, Source) and isinstance(raw, dict) and set(raw) == RUN_FIELDS)
    require(all(positive(raw[key]) for key in (
        'repository_id', 'workflow_id', 'run_id', 'run_number', 'run_attempt')))
    require((raw['repository_id'], raw['workflow_id']) == (source.repository_id, source.workflow_id))
    require(raw['event'] in ('push', 'pull_request', 'workflow_dispatch'))
    require(raw['ref'] in ('refs/heads/main', 'refs/heads/develop', 'other'))
    require(raw['status'] in STATUSES and raw['conclusion'] in CONCLUSIONS)
    require(raw['status'] == 'completed' or raw['conclusion'] is None)
    require(isinstance(raw['head_sha'], str) and HEX40.fullmatch(raw['head_sha']))
    jobs = raw['jobs']
    require(isinstance(jobs, dict) and set(jobs) <= set(source.required_jobs))
    for value in jobs.values():
        require(isinstance(value, dict) and set(value) == {'status', 'conclusion'})
        require(value['status'] in STATUSES and value['conclusion'] in CONCLUSIONS)
        require(value['status'] == 'completed' or value['conclusion'] is None)
    return deepcopy(raw)


def stream_key(run):
    return f"{run['repository_id']}:{run['workflow_id']}:{run['event']}:{run['ref']}"


def event_key(run):
    return f"{run['repository_id']}:{run['workflow_id']}:{run['run_id']}:{run['run_attempt']}:ci"


def full_success(run, source):
    return (run['status'] == 'completed' and run['conclusion'] == 'success'
            and set(run['jobs']) == set(source.required_jobs)
            and all(job == {'status': 'completed', 'conclusion': 'success'} for job in run['jobs'].values()))


def render(run, source, kind):
    branch = run['ref'].removeprefix('refs/heads/')
    sentence = '검증에 실패했어요.' if kind == 'FAILED' else '검증 통과를 확인했어요.'
    content = f'{source.label} {branch} {sentence}'
    if source.public_repository is not None:
        content += (f"\n커밋: {run['head_sha'][:8]}\n"
                    f"https://github.com/{source.public_repository}/actions/runs/{run['run_id']}")
    return {'content': content}


def new_state(policy):
    return {'schema': 1, 'policy': policy.fingerprint(), 'streams': {}, 'outbox': [], 'meta': {}}


def validate_state(state, policy):
    require(isinstance(state, dict) and set(state) == {'schema', 'policy', 'streams', 'outbox', 'meta'})
    require(type(state['schema']) is int and state['schema'] == 1 and state['policy'] == policy.fingerprint())
    require(isinstance(state['streams'], dict) and len(state['streams']) <= policy.max_streams)
    for key, cursor in state['streams'].items():
        require(isinstance(cursor, dict) and set(cursor) == {'run', 'condition'})
        run = normalize(cursor['run'], policy)
        require(key == stream_key(run) and run['event'] == 'push' and run['ref'] != 'other')
        require(cursor['condition'] in ('HEALTHY', 'FAILED', 'UNKNOWN'))
    require(isinstance(state['meta'], dict) and set(state['meta']) <= {'webhook_retry_after'})
    for value in state['meta'].values():
        epoch(value)
    require(isinstance(state['outbox'], list) and len(state['outbox']) <= policy.max_outbox)
    identities = set()
    for row in state['outbox']:
        require(isinstance(row, dict) and set(row) == {
            'id', 'run', 'kind', 'payload', 'created', 'delivery', 'attempts', 'next_attempt', 'code', 'message_id'})
        run = normalize(row['run'], policy)
        source = policy.source(run['repository_id'], run['workflow_id'])
        require(run['event'] == 'push' and run['ref'] != 'other')
        require(row['id'] == event_key(run) and row['id'] not in identities)
        identities.add(row['id'])
        require(row['kind'] in ('FAILED', 'RECOVERED'))
        require((run['status'] == 'completed' and run['conclusion'] in ('failure', 'timed_out'))
                if row['kind'] == 'FAILED' else full_success(run, source))
        require(row['payload'] == json.dumps(render(run, source, row['kind']), ensure_ascii=False))
        require(row['delivery'] in DELIVERIES and row['code'] in CODES)
        require(type(row['attempts']) is int and 0 <= row['attempts'] <= notify.MAX_ATTEMPTS)
        require(row['message_id'] is None or (
            isinstance(row['message_id'], str) and SNOWFLAKE.fullmatch(row['message_id'])))
        require(row['delivery'] != 'SENT' or row['message_id'] is not None)
        epoch(row['created'])
        epoch(row['next_attempt'])
    require(len(json.dumps(state, ensure_ascii=False).encode()) <= policy.max_bytes)
    return state


@dataclass(frozen=True)
class Projection:
    state: dict
    code: str
    event_id: str | None = None


def project(metadata, state, policy, *, now, authenticate=None):
    """Project a candidate without I/O; the independently supplied port defaults closed."""
    epoch(now)
    validate_state(state, policy)
    try:
        run = normalize(metadata, policy)
    except (OpsError, TypeError):
        return Projection(deepcopy(state), 'METADATA_REJECTED')
    if not callable(authenticate):
        return Projection(deepcopy(state), 'INPUT_UNAUTHENTICATED')
    try:
        authenticated = authenticate(deepcopy(run)) is True
    except Exception:
        authenticated = False
    if not authenticated:
        return Projection(deepcopy(state), 'INPUT_UNAUTHENTICATED')
    if run['event'] != 'push' or run['ref'] == 'other':
        return Projection(deepcopy(state), 'OUT_OF_SCOPE')
    source = policy.source(run['repository_id'], run['workflow_id'])
    key = stream_key(run)
    old = state['streams'].get(key)
    if old:
        previous = old['run']
        order = (run['run_number'], run['run_attempt'])
        prior_order = (previous['run_number'], previous['run_attempt'])
        if order < prior_order:
            return Projection(deepcopy(state), 'OLDER_RUN')
        if ((run['run_number'] == previous['run_number'] and run['run_id'] != previous['run_id'])
                or (run['run_id'] == previous['run_id'] and
                    (run['run_number'] != previous['run_number'] or run['head_sha'] != previous['head_sha']))):
            return Projection(deepcopy(state), 'RUN_IDENTITY_CONFLICT')
        if order == prior_order:
            if previous['status'] == 'completed':
                if run['status'] != 'completed' or run['conclusion'] != previous['conclusion']:
                    return Projection(deepcopy(state), 'RUN_IDENTITY_CONFLICT')
                if full_success(previous, source) or not full_success(run, source):
                    return Projection(deepcopy(state), 'DUPLICATE_RUN')
            elif (run == previous or
                  run['status'] == 'queued' and previous['status'] == 'in_progress'):
                return Projection(deepcopy(state), 'DUPLICATE_RUN')
    condition = old['condition'] if old else 'UNKNOWN'
    kind = None
    if run['status'] == 'completed' and run['conclusion'] in ('failure', 'timed_out'):
        if condition != 'FAILED':
            kind = 'FAILED'
        condition = 'FAILED'
    elif full_success(run, source):
        if condition == 'FAILED':
            kind = 'RECOVERED'
        condition = 'HEALTHY'
    candidate = deepcopy(state)
    candidate['streams'][key] = {'run': run, 'condition': condition}
    if kind:
        candidate['outbox'].append({
            'id': event_key(run), 'run': run, 'kind': kind,
            'payload': json.dumps(render(run, source, kind), ensure_ascii=False),
            'created': now, 'delivery': 'PENDING', 'attempts': 0, 'next_attempt': now,
            'code': None, 'message_id': None})
    try:
        validate_state(candidate, policy)
        # Reserve bounded space for later acknowledgement fields and rate limits.
        require(len(json.dumps(candidate, ensure_ascii=False).encode())
                + 256 * (len(candidate['outbox']) + 1) <= policy.max_bytes)
    except OpsError:
        return Projection(deepcopy(state), 'STATE_CAPACITY_HOLD')
    return Projection(candidate, 'ENQUEUED' if kind else 'CURSOR_ONLY', event_key(run) if kind else None)


class JsonState:
    """Exclusive, owner-private snapshot implementing only the notification store port."""

    def __init__(self, directory, policy, *, writer=atomic_json):
        self.directory = Path(directory)
        self.policy = policy
        self.writer = writer
        self.state = None
        self.fd = None
        self.poisoned = False

    def __enter__(self):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o700)
        self.fd = os.open(self.directory / 'delivery.lock',
                          os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(self.fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = self.directory / 'state.json'
            if path.exists() or path.is_symlink():
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
                try:
                    info = os.fstat(fd)
                    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                            and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)
                    with os.fdopen(fd, 'rb', closefd=False) as handle:
                        raw = handle.read(self.policy.max_bytes + 1)
                    require(len(raw) <= self.policy.max_bytes)
                    self.state = validate_state(json.loads(raw), self.policy)
                finally:
                    os.close(fd)
            else:
                self.state = new_state(self.policy)
            return self
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise

    def __exit__(self, *_args):
        os.close(self.fd)
        self.fd = None

    def _ready(self):
        require(self.fd is not None and not self.poisoned)

    def _save(self, candidate):
        self._ready()
        validate_state(candidate, self.policy)
        try:
            self.writer(self.directory / 'state.json', candidate)
        except BaseException:
            # An uncertain write must stop this adapter until a fresh locked read.
            self.poisoned = True
            raise
        self.state = candidate

    def ingest(self, metadata, *, now, authenticate=None):
        self._ready()
        result = project(metadata, self.state, self.policy, now=now, authenticate=authenticate)
        if result.state != self.state:
            self._save(result.state)
        return result

    def ingest_batch(self, metadata, *, now, authenticate=None):
        """Project one complete source in memory and save its cursor/outbox once."""
        self._ready()
        require(type(metadata) in (list, tuple) and len(metadata) <= 1000)
        candidate = deepcopy(self.state)
        for run in metadata:
            result = project(run, candidate, self.policy, now=now, authenticate=authenticate)
            if result.code not in {'ENQUEUED', 'CURSOR_ONLY', 'DUPLICATE_RUN', 'OLDER_RUN'}:
                return Projection(deepcopy(self.state), 'BATCH_HELD')
            candidate = result.state
        if candidate == self.state:
            return Projection(candidate, 'BATCH_UNCHANGED')
        self._save(candidate)
        return Projection(deepcopy(candidate), 'BATCH_APPLIED')

    def meta(self, key):
        self._ready()
        require(key == 'webhook_retry_after')
        return self.state['meta'].get(key)

    def set_meta(self, key, value):
        self._ready()
        require(key == 'webhook_retry_after')
        candidate = deepcopy(self.state)
        candidate['meta'][key] = epoch(value)
        self._save(candidate)

    def outbox(self, deliveries):
        self._ready()
        require(set(deliveries) <= DELIVERIES)
        return deepcopy([row for row in self.state['outbox'] if row['delivery'] in deliveries])

    def update_outbox(self, row_id, **fields):
        self._ready()
        require(set(fields) <= {'delivery', 'attempts', 'next_attempt', 'code', 'message_id'})
        candidate = deepcopy(self.state)
        rows = [row for row in candidate['outbox'] if row['id'] == row_id]
        require(len(rows) == 1)
        rows[0].update(fields)
        self._save(candidate)

    def dispatch(self, webhook, *, now, sender, admit=None):
        """The explicit transport port receives the required destination binding."""
        self._ready()
        epoch(now)
        if not callable(admit):
            return 0

        def bound_send(value, payload):
            def current_admission():
                self._ready()
                require(self.state['policy'] == self.policy.fingerprint())
                return admit(self.policy.binding_id, self.policy.channel_id, deepcopy(payload)) is True

            return sender(value, payload, expected_channel_id=self.policy.channel_id, before_post=current_admission)

        # Each guarded send performs at most one GET and one POST, each with its
        # own timeout. This request bound is not an absolute wall-clock deadline.
        return notify.dispatch(self, webhook, now, sender=bound_send, send_limit=2)
