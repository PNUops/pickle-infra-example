#!/usr/bin/env python3
"""Inspect a development artifact locally without credentials or deployment.

GitHub run metadata is evidence supplied by the caller, not authenticated by this
offline check. A matching result never authorizes an event or a server operation.
"""
import argparse
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import stat
import sys

REPOSITORIES = {'api': 'PNUops/pickle-api', 'console': 'PNUops/pickle-console'}
HEX40 = re.compile(r'[0-9a-f]{40}\Z')
HEX64 = re.compile(r'[0-9a-f]{64}\Z')
SPEC = importlib.util.spec_from_file_location('fixed_dev_receiver', Path(__file__).with_name('dev-deploy-receiver.py'))
RECEIVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECEIVER)


class InvalidEvidence(ValueError):
    """Reject unsupported metadata without reflecting file contents in errors."""


def require(condition):
    if not condition:
        raise InvalidEvidence('unsupported preflight evidence')


def regular(path, limit=None):
    path = Path(path)
    metadata = path.lstat()
    require(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
            and (limit is None or metadata.st_size <= limit))
    return path


def inspect(evidence, manifest, artifact=None, receiver_config=None):
    require(isinstance(evidence, dict) and set(evidence) == {'target', 'commit', 'verify', 'package'})
    target, commit, verify, package = (evidence[k] for k in ('target', 'commit', 'verify', 'package'))
    require(target in REPOSITORIES and isinstance(commit, str) and HEX40.fullmatch(commit))
    require(isinstance(verify, dict) and set(verify) == {
        'repository', 'path', 'id', 'run_attempt', 'event', 'head_branch', 'head_sha', 'status', 'conclusion'})
    require(type(verify['id']) is int and verify['id'] > 0
            and type(verify['run_attempt']) is int and verify['run_attempt'] > 0)
    require(isinstance(manifest, dict) and manifest.get('environment') == 'dev'
            and isinstance(manifest.get('allowed_commits'), dict)
            and isinstance(manifest.get('approved_artifacts'), dict))
    require(isinstance(manifest['approved_artifacts'].get(target, {}), dict))
    require(isinstance(receiver_config, dict)
            and isinstance(receiver_config.get('maximum_bytes'), dict)
            and type(receiver_config['maximum_bytes'].get(target)) is int
            and receiver_config['maximum_bytes'][target] > 0)
    blockers = []
    if not (verify['repository'] == REPOSITORIES[target]
            and verify['path'] == '.github/workflows/verify.yml'
            and verify['event'] == 'push' and verify['head_branch'] == 'develop'
            and verify['head_sha'] == commit and verify['status'] == 'completed'
            and verify['conclusion'] == 'success'):
        blockers.append('exact-develop-push-verify-not-successful')
    if manifest['allowed_commits'].get(target) != commit:
        blockers.append('source-not-in-supplied-approval-manifest')
    header = None
    if package is None:
        blockers.append('deployable-package-provenance-missing')
    else:
        require(isinstance(package, dict) and set(package) == {
            'repository', 'run_id', 'run_attempt', 'source_sha', 'target', 'build_target',
            'filename', 'file_sha256', 'file_size', 'actions_artifact_id'})
        require(isinstance(package['file_sha256'], str) and HEX64.fullmatch(package['file_sha256'])
                and type(package['file_size']) is int and package['file_size'] > 0
                and type(package['actions_artifact_id']) is int and package['actions_artifact_id'] > 0
                and type(package['run_id']) is int and type(package['run_attempt']) is int)
        expected_filename = 'artifact.jar' if target == 'api' else 'artifact.tar.gz'
        if not (package['repository'] == REPOSITORIES[target]
                and package['run_id'] == verify['id']
                and package['run_attempt'] == verify['run_attempt']
                and package['source_sha'] == commit and package['target'] == target
                and package['build_target'] == 'development' and package['filename'] == expected_filename):
            blockers.append('package-not-bound-to-verified-development-build')
        if artifact is None:
            blockers.append('local-artifact-bytes-missing')
        else:
            selected = regular(artifact)
            with selected.open('rb') as stream:
                metadata = selected.stat()
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if metadata.st_size != package['file_size'] or digest != package['file_sha256']:
                blockers.append('local-artifact-size-or-sha256-mismatch')
        request = {'version': 1, 'action': 'check', 'target': target, 'commit': commit,
                   'sha256': package['file_sha256'], 'size': package['file_size']}
        # Reuse the installed protocol's source/digest/size admission rules. No
        # protected file, staging, receive, execute or process function is called.
        try:
            header = RECEIVER.header(io.BytesIO((json.dumps(request) + '\n').encode()), receiver_config, manifest)
        except (RECEIVER.Refusal, KeyError, TypeError):
            blockers.append('fixed-receiver-source-digest-or-size-pin-mismatch')
    if blockers:
        header = None
    return {'schema': 'development-delivery-preflight-v1', 'target': target, 'commit': commit,
            'result': 'blocked' if blockers else 'local-source-and-pin-match',
            'blockers': blockers, 'receiver_check_header': header,
            'github_metadata_authenticated': False, 'live_manifest_freshness_verified': False,
            'network_or_ssh_used': False, 'receiver_executed': False, 'deployment_authorized': False}


def read_json(path):
    return json.loads(regular(path, 1024**2).read_text(), object_pairs_hook=RECEIVER.unique_object)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence', required=True)
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--receiver-config', required=True)
    parser.add_argument('--artifact')
    args = parser.parse_args()
    result = inspect(read_json(args.evidence), read_json(args.manifest), args.artifact,
                     read_json(args.receiver_config))
    print(json.dumps(result, sort_keys=True))
    return 2 if result['blockers'] else 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, KeyError, RECEIVER.Refusal):
        print(json.dumps({'result': 'invalid-evidence', 'network_or_ssh_used': False,
                          'receiver_executed': False, 'deployment_authorized': False}))
        raise SystemExit(1)
