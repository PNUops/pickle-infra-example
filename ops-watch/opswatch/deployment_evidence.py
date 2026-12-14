"""Pure publication candidates for independently verified deployment receipts.

There is no deployment, collector, registration or delivery entry point here.
Observation uses explicit caller-owned ports only. Receipt validation checks
consistency, not authenticity or permission to deploy. Source and build-manifest
provenance require separately injected verification; an old receipt alone is not
sufficient evidence.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import math
import re

from .util import OpsError

HEX40 = re.compile(r'[0-9a-f]{40}\Z')
HEX64 = re.compile(r'[0-9a-f]{64}\Z')
IDENTITY = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
LABEL = re.compile(r'[가-힣A-Za-z0-9 ()_-]{1,48}\Z')
RUNTIME_KINDS = {'api': 'running-jar', 'llm-gateway': 'running-binary', 'console': 'served-index'}
HEALTH_KINDS = {'api': 'readiness', 'llm-gateway': 'readiness', 'console': 'assets'}
PHASES = {'APPLIED', 'ROLLED_BACK'}
RECEIPT_FIELDS = {'source_id', 'operation_id', 'attempt', 'phase', 'target', 'environment',
                  'service_commit', 'tool_commit', 'script_sha256', 'manifest_id', 'bundle_sha256',
                  'started_at', 'completed_at', 'runtime', 'health'}


def require(value):
    if not value:
        raise OpsError('DEPLOYMENT_EVIDENCE_INVALID')


def identity(value):
    return isinstance(value, str) and IDENTITY.fullmatch(value)


def digest(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value)


def epoch(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


@dataclass(frozen=True)
class BuildManifest:
    manifest_id: str
    target: str
    service_commit: str
    bundle_sha256: str
    runtime_kind: str
    runtime_sha256: str

    def __post_init__(self):
        require(identity(self.manifest_id) and self.target in RUNTIME_KINDS)
        require(digest(self.service_commit, HEX40) and digest(self.bundle_sha256, HEX64)
                and digest(self.runtime_sha256, HEX64))
        require(self.runtime_kind == RUNTIME_KINDS[self.target])
        # Only the API input is the same file as the selected runtime artifact.
        require(self.target != 'api' or self.bundle_sha256 == self.runtime_sha256)


@dataclass(frozen=True)
class Operation:
    source_id: str
    operation_id: str
    attempt: int
    phase: str
    target: str
    environment: str
    service_commit: str
    tool_commit: str
    script_sha256: str
    manifest_id: str
    not_before: float
    max_age_seconds: int = 300

    def __post_init__(self):
        require(identity(self.source_id) and identity(self.operation_id) and identity(self.manifest_id))
        require(type(self.attempt) is int and 0 < self.attempt < 2 ** 63)
        require(self.phase in PHASES and self.target in RUNTIME_KINDS and self.environment in ('dev', 'prod'))
        require(digest(self.service_commit, HEX40) and digest(self.tool_commit, HEX40)
                and digest(self.script_sha256, HEX64))
        require(epoch(self.not_before) and type(self.max_age_seconds) is int and 1 <= self.max_age_seconds <= 3600)


@dataclass(frozen=True)
class Binding:
    binding_id: str
    label: str
    show_commit: bool = False

    def __post_init__(self):
        require(identity(self.binding_id) and isinstance(self.label, str) and LABEL.fullmatch(self.label))
        require(type(self.show_commit) is bool)


@dataclass(frozen=True)
class Publication:
    binding_id: str
    event_id: str
    content: str


@dataclass(frozen=True)
class Decision:
    code: str
    candidate: Publication | None = None


def normalize(raw):
    require(isinstance(raw, dict) and set(raw) == RECEIPT_FIELDS)
    require(all(identity(raw[key]) for key in ('source_id', 'operation_id', 'manifest_id')))
    require(type(raw['attempt']) is int and 0 < raw['attempt'] < 2 ** 63)
    require(isinstance(raw['phase'], str) and re.fullmatch(r'[A-Z_-]{1,32}', raw['phase']))
    require(raw['target'] in RUNTIME_KINDS and raw['environment'] in ('dev', 'prod'))
    require(digest(raw['service_commit'], HEX40) and digest(raw['tool_commit'], HEX40)
            and digest(raw['script_sha256'], HEX64) and digest(raw['bundle_sha256'], HEX64))
    require(epoch(raw['started_at']) and epoch(raw['completed_at']))
    runtime, health = raw['runtime'], raw['health']
    require(isinstance(runtime, dict) and set(runtime) == {'kind', 'sha256', 'active', 'observed_at'})
    require(runtime['kind'] in RUNTIME_KINDS.values() and digest(runtime['sha256'], HEX64)
            and type(runtime['active']) is bool and epoch(runtime['observed_at']))
    require(isinstance(health, dict) and set(health) == {'kind', 'status', 'observed_at'})
    require(health['kind'] in HEALTH_KINDS.values() and health['status'] in ('HEALTHY', 'FAILED', 'UNKNOWN')
            and epoch(health['observed_at']))
    return deepcopy(raw)


def verified(port, *args):
    if not callable(port):
        return False
    try:
        return port(*deepcopy(args)) is True
    except Exception:
        return False


def project_apply(raw, operation, manifest, binding, *, now,
                  authenticate_source=None, authenticate_manifest=None):
    """Return no publication until both independent provenance ports accept it.

    The source port binds a receipt to the selected operation and producer code,
    and independently establishes that health belongs to that selected runtime.
    Authenticated fields and timestamp order alone do not establish this link.
    The manifest port establishes the trusted build's commit/bundle/runtime map.
    Neither callback is provided by this module or inferred from receipt fields.
    """
    if not (isinstance(operation, Operation) and isinstance(manifest, BuildManifest)
            and isinstance(binding, Binding) and epoch(now)):
        return Decision('CONFIGURATION_REJECTED')
    try:
        receipt = normalize(raw)
    except (OpsError, TypeError):
        return Decision('RECEIPT_REJECTED')
    if receipt['phase'] not in PHASES:
        return Decision('PHASE_UNSUPPORTED')
    for fields, code in (
            (('source_id',), 'SOURCE_MISMATCH'),
            (('operation_id', 'attempt'), 'OPERATION_MISMATCH'),
            (('phase',), 'PHASE_MISMATCH'),
            (('target',), 'TARGET_MISMATCH'),
            (('environment',), 'ENVIRONMENT_MISMATCH'),
            (('service_commit',), 'COMMIT_MISMATCH'),
            (('tool_commit', 'script_sha256'), 'TOOL_MISMATCH'),
            (('manifest_id',), 'MANIFEST_MISMATCH')):
        if any(receipt[key] != getattr(operation, key) for key in fields):
            return Decision(code)
    if (manifest.manifest_id != operation.manifest_id or manifest.target != operation.target
            or manifest.service_commit != operation.service_commit
            or manifest.bundle_sha256 != receipt['bundle_sha256']):
        return Decision('MANIFEST_MISMATCH')
    runtime, health = receipt['runtime'], receipt['health']
    if (runtime['kind'] != manifest.runtime_kind or runtime['sha256'] != manifest.runtime_sha256
            or not runtime['active']):
        return Decision('RUNTIME_UNVERIFIED')
    if health['kind'] != HEALTH_KINDS[operation.target] or health['status'] != 'HEALTHY':
        return Decision('HEALTH_UNVERIFIED')
    if not (operation.not_before <= receipt['started_at'] <= runtime['observed_at']
            <= health['observed_at'] <= receipt['completed_at'] <= now
            and now - runtime['observed_at'] <= operation.max_age_seconds
            and now - health['observed_at'] <= operation.max_age_seconds
            and now - receipt['completed_at'] <= operation.max_age_seconds):
        return Decision('OBSERVATION_OUT_OF_WINDOW')
    if not verified(authenticate_source, receipt, operation):
        return Decision('SOURCE_UNAUTHENTICATED')
    if not verified(authenticate_manifest, manifest):
        return Decision('MANIFEST_UNAUTHENTICATED')
    environment = {'dev': '개발', 'prod': '운영'}[operation.environment]
    sentence = '적용을 마쳤어요.' if operation.phase == 'APPLIED' else '이전 버전 복원을 확인했어요.'
    content = f'{binding.label} {environment} {sentence}'
    if binding.show_commit:
        content += f'\n커밋: {manifest.service_commit[:8]}'
    event_id = (f'{operation.source_id}:{operation.operation_id}:{operation.attempt}:'
                f'{operation.target}:{operation.environment}:{operation.phase}')
    return Decision('CANDIDATE', Publication(binding.binding_id, event_id, content))


def runtime_observation(raw):
    require(isinstance(raw, dict) and set(raw) == {'identity', 'kind', 'sha256', 'active', 'observed_at'})
    require(identity(raw['identity']) and raw['kind'] in RUNTIME_KINDS.values()
            and digest(raw['sha256'], HEX64) and type(raw['active']) is bool and epoch(raw['observed_at']))
    return deepcopy(raw)


def health_observation(raw):
    require(isinstance(raw, dict) and set(raw) == {
        'kind', 'status', 'observed_at', 'runtime_identity', 'runtime_sha256'})
    require(raw['kind'] in HEALTH_KINDS.values() and raw['status'] in ('HEALTHY', 'FAILED', 'UNKNOWN')
            and epoch(raw['observed_at']) and identity(raw['runtime_identity'])
            and digest(raw['runtime_sha256'], HEX64))
    return deepcopy(raw)


def capture_after_operation(operation, manifest, binding, *, read_receipt=None,
                            observe_runtime=None, observe_health=None, clock=None,
                            authenticate_source=None, authenticate_manifest=None):
    """Observe an already completed operation without invoking deployment code.

    read_receipt supplies the existing deployer's latest success receipt. Two
    runtime observations bracket health, and must agree in identity and digest.
    authenticate_source receives the sanitized observation trace and operation;
    it must independently establish the actual operation, source/tool identity,
    and health/runtime association. A callback name or matching JSON is not proof.
    All ports default closed; none is implemented with live I/O in this module.
    """
    if not (isinstance(operation, Operation) and isinstance(manifest, BuildManifest) and isinstance(binding, Binding)):
        return Decision('CONFIGURATION_REJECTED')
    if not callable(authenticate_source):
        return Decision('SOURCE_UNAUTHENTICATED')
    if not callable(authenticate_manifest):
        return Decision('MANIFEST_UNAUTHENTICATED')
    if not all(callable(port) for port in (read_receipt, observe_runtime, observe_health, clock)):
        return Decision('OBSERVATION_PORTS_REQUIRED')
    try:
        started = clock()
        legacy = read_receipt(operation)
        before = runtime_observation(observe_runtime(operation, manifest))
        health = health_observation(observe_health(operation, deepcopy(before)))
        after = runtime_observation(observe_runtime(operation, manifest))
        completed = clock()
    except (OpsError, TypeError):
        return Decision('OBSERVATION_REJECTED')
    except Exception:
        return Decision('OBSERVATION_UNAVAILABLE')
    digest_key = 'index_sha256' if operation.target == 'console' else 'artifact_sha256'
    if (not isinstance(legacy, dict)
            or set(legacy) != {'environment', 'target', 'commit', 'completed_at', digest_key}
            or legacy['environment'] != operation.environment or legacy['target'] != operation.target
            or legacy['commit'] != operation.service_commit or legacy[digest_key] != manifest.runtime_sha256
            or not epoch(legacy['completed_at'])):
        return Decision('LEGACY_RECEIPT_MISMATCH')
    if (not before['active'] or not after['active']
            or any(before[key] != after[key] for key in ('identity', 'kind', 'sha256'))):
        return Decision('RUNTIME_CHANGED')
    if (health['status'] != 'HEALTHY' or health['runtime_identity'] != before['identity']
            or health['runtime_sha256'] != before['sha256']):
        return Decision('HEALTH_UNVERIFIED')
    if not (epoch(started) and epoch(completed)
            and operation.not_before <= legacy['completed_at'] <= started <= before['observed_at']
            <= health['observed_at'] <= after['observed_at'] <= completed
            and completed - legacy['completed_at'] <= operation.max_age_seconds
            and completed - after['observed_at'] <= operation.max_age_seconds):
        return Decision('OBSERVATION_OUT_OF_WINDOW')
    receipt = {
        'source_id': operation.source_id, 'operation_id': operation.operation_id, 'attempt': operation.attempt,
        'phase': operation.phase, 'target': operation.target, 'environment': operation.environment,
        'service_commit': operation.service_commit, 'tool_commit': operation.tool_commit,
        'script_sha256': operation.script_sha256, 'manifest_id': operation.manifest_id,
        'bundle_sha256': manifest.bundle_sha256, 'started_at': started, 'completed_at': completed,
        'runtime': {key: before[key] for key in ('kind', 'sha256', 'active', 'observed_at')},
        'health': {key: health[key] for key in ('kind', 'status', 'observed_at')}}
    trace = {'legacy_receipt': deepcopy(legacy), 'runtime_before': before, 'health': health,
             'runtime_after': after, 'capture_started_at': started, 'capture_completed_at': completed}

    def source_provenance(_receipt, selected):
        return authenticate_source(deepcopy(trace), selected) is True

    return project_apply(receipt, operation, manifest, binding, now=completed,
                         authenticate_source=source_provenance, authenticate_manifest=authenticate_manifest)
