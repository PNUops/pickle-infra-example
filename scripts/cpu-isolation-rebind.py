#!/usr/bin/env python3
"""Verify or replace an installed CPU isolation bundle without changing CPU masks."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


POLICY = Path('/etc/pickle/cpu-isolation/policy.json')
PROGRAM = Path('/usr/local/libexec/pickle-cpu-isolation.py')
HOOK = Path('/var/lib/vz/snippets/pickle-cpu-isolation-hook.py')
RECORD_PATHS = {
    'policy': POLICY,
    'program': PROGRAM,
    'hook': HOOK,
    'approval': POLICY.parent / 'approval.json',
    'authority': POLICY.parent / 'authority.json',
    'manifest': POLICY.parent / 'installed-manifest.json',
}
LOCK = Path('/run/lock/pickle-cpu-isolation-rebind.lock')
BACKUPS = Path('/var/backups')
MAX_INPUT = 1024 * 1024


class RebindError(ValueError):
    """A custody, compatibility or execution precondition is unmet."""


def require(condition, message):
    if not condition:
        raise RebindError(message)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def directory(path):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            'directory is not protected and root-owned')


def read(path):
    directory(path.parent)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and not info.st_mode & 0o022 and 0 < info.st_size <= MAX_INPUT,
                'file is not protected and root-owned')
        value = stream.read(MAX_INPUT + 1)
        after = os.fstat(stream.fileno())
        named = path.lstat()
    require(len(value) == info.st_size and (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
            == (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns)
            == (named.st_dev, named.st_ino, named.st_mtime_ns, named.st_ctime_ns),
            'protected file changed during read')
    return value, stat.S_IMODE(info.st_mode)


def module(name, filename, program):
    spec = importlib.util.spec_from_loader(name, loader=None)
    instance = importlib.util.module_from_spec(spec)
    instance.__file__ = str(filename)
    sys.modules[name] = instance
    exec(compile(program, instance.__file__, 'exec'), instance.__dict__)
    return instance


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def save(path, value, mode=0o600):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode), 'wb') as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


def replace(path, expected, replacement):
    directory(path.parent)
    require(read(path) == expected, 'installed asset changed before replacement')
    payload, mode = replacement
    fd, name = tempfile.mkstemp(prefix='.cpu-isolation-rebind.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        require(read(path) == expected, 'installed asset changed during replacement')
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def upgrade_lock():
    # /run/lock itself may be sticky and group-writable. Open the exact inode
    # with O_NOFOLLOW; the held file must be a single root-only regular file.
    with os.fdopen(os.open(LOCK, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600), 'r+b') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600, 'untrusted rebind lock')
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def current_bundle():
    return {name: read(path) for name, path in RECORD_PATHS.items()}


def bundle_hashes(bundle):
    return {name: digest(payload) for name, (payload, _) in bundle.items()}


def cpu_unit_active():
    require(subprocess.run(['systemctl', 'is-active', '--quiet', 'pickle-cpu-isolation.service'],
                           check=False, timeout=12).returncode == 0, 'CPU isolation unit is inactive')


def verify_compatible_policy(old, new):
    fields = {'schema_version', 'expected_kernel', 'expected_kernel_alternatives'}
    retained = {key: value for key, value in old.items() if key not in fields}
    require(retained == {key: value for key, value in new.items() if key not in fields},
            'rebind changes topology policy, classifiers or PVE code pins')
    supported = {new['expected_kernel'], *new.get('expected_kernel_alternatives', [])}
    previous = {old['expected_kernel'], *old.get('expected_kernel_alternatives', [])}
    require(previous.issubset(supported), 'rebind removes a previously approved boot fallback')


def build_plan(old_bundle, candidate, approval_path, authority_path, program_sha256):
    cpu_unit_active()
    old = module('installed_cpu_isolation', PROGRAM, old_bundle['program'][0])
    old_policy = old.validate_config(old.load_json(old_bundle['policy'][0]))
    old.installed_custody(old_policy)
    before = old.observe(old_policy)
    old_authority = digest(old_bundle['authority'][0])
    old.verify(old_policy, before, authority_sha256=old_authority)
    program, _ = read(candidate / 'program.py')
    policy_raw, _ = read(candidate / 'policy.json')
    approval_raw, _ = read(approval_path)
    authority_raw, _ = read(authority_path)
    require(re.fullmatch('[a-f0-9]{64}', program_sha256) and digest(program) == program_sha256,
            'candidate executable digest differs')
    bindings = {
        'schema_version': 1, 'operation': 'installed-cpu-isolation-rebind',
        'node': old_policy['node'], 'before': bundle_hashes(old_bundle),
        'candidate': {'program': digest(program), 'policy': digest(policy_raw)},
    }
    require(old.load_json(authority_raw) == bindings and authority_raw == encode(bindings),
            'rebind authority does not bind the exact before and candidate bytes')
    approval = old.load_json(approval_raw)
    require(approval.get('program_sha256') == digest(program)
            and approval.get('policy_sha256') == digest(policy_raw)
            and approval.get('authority_sha256') == digest(authority_raw),
            'candidate is not covered by the protected approval')
    new = module('candidate_cpu_isolation', PROGRAM, program)
    new_policy = new.validate_config(new.load_json(policy_raw))
    require(new.canonical(new_policy) == policy_raw, 'candidate policy is not canonical')
    require(new.APPLY_REVIEWED is True, 'candidate has no reviewed boot application')
    verify_compatible_policy(old_policy, new_policy)
    grant = new.approval(approval_raw, new_policy, program)
    require(grant['nonce'] != old.load_json(old_bundle['approval'][0])['nonce'],
            'candidate must start a new approval attempt')
    expected, rendered = new.render(new_policy, before['topology'], program)
    previous, previous_rendered = old.render(old_policy, before['topology'], old_bundle['program'][0])
    require(expected['masks'] == previous['masks'], 'rendered CPU masks differ')
    allowed = {str(POLICY), str(PROGRAM), str(HOOK)}
    require({k: v for k, v in rendered.items() if k not in allowed}
            == {k: v for k, v in previous_rendered.items() if k not in allowed},
            'rendered control units differ')
    require({k: v for k, v in expected['files'].items() if k not in allowed}
            == {k: v for k, v in previous['files'].items() if k not in allowed},
            'rendered control unit custody differs')
    candidate_bundle = {name: (rendered[str(RECORD_PATHS[name])],
                                int(expected['files'][str(RECORD_PATHS[name])]['mode'], 8))
                        for name in ('policy', 'program', 'hook')}
    candidate_bundle.update(approval=(approval_raw, 0o600), authority=(authority_raw, 0o600),
                            manifest=(new.canonical(expected), 0o600))
    new.verify(new_policy, new.observe(new_policy), authority_sha256=digest(authority_raw))
    require(current_bundle() == old_bundle, 'installed bundle drifted during rebind preflight')
    return old, new, old_policy, new_policy, before, candidate_bundle, grant


def observe_unchanged(core, policy, before):
    cpu_unit_active()
    observed = core.observe(policy)
    require(observed['boot_id'] == before['boot_id'] and observed['guests'] == before['guests'],
            'host or guest lifecycle changed during rebind')
    return observed


def verify_after(core, policy, before, authority_sha256):
    observed = observe_unchanged(core, policy, before)
    return observed, core.verify(policy, observed, authority_sha256=authority_sha256)


def rebind(old_bundle, plan):
    old, new, old_policy, new_policy, before, candidate, grant = plan
    approval = candidate['approval'][0]
    program = candidate['program'][0]
    authority_sha256 = digest(candidate['authority'][0])
    attempt = BACKUPS / ('pickle-cpu-isolation-' + grant['nonce'])
    directory(BACKUPS)
    attempt.mkdir(mode=0o700)
    for label, bundle in (('rebind-prior', old_bundle), ('rebind-candidate', candidate)):
        directory_path = attempt / label
        directory_path.mkdir(mode=0o700)
        for name, (value, mode) in bundle.items():
            save(directory_path / name, value, mode)
    save(attempt / 'rebind-intent.json', encode({
        'node': new_policy['node'], 'old': bundle_hashes(old_bundle), 'new': bundle_hashes(candidate),
        'boot_id': before['boot_id'], 'unchanged_runtime_masks': True,
    }))
    save(attempt / 'before.json', old.canonical(before))
    try:
        require(current_bundle() == old_bundle, 'installed bundle changed since validation')
        for name in ('program', 'hook', 'policy', 'authority', 'approval', 'manifest'):
            new.approval(approval, new_policy, program)
            replace(RECORD_PATHS[name], old_bundle[name], candidate[name])
        require(current_bundle() == candidate, 'installed candidate bytes differ from plan')
        after, verified = verify_after(new, new_policy, before, authority_sha256)
        new.approval(approval, new_policy, program)
        save(attempt / 'after.json', new.canonical(after))
        save(attempt / 'installation-complete.json', new.canonical(verified))
        # The service stays active. Native attestation here checks the effective
        # CPU boundary and the new fixed startup/hook bytes on this boot.
        _, activated = verify_after(new, new_policy, before, authority_sha256)
        new.approval(approval, new_policy, program)
        save(attempt / 'activation-complete.json', new.canonical(activated))
        new.installed_custody(new_policy)
        save(attempt / 'rebind-complete.json', encode({
            'node': new_policy['node'], 'boot_id': after['boot_id'], 'candidate': bundle_hashes(candidate),
            'actual_running_kernel': after['kernel'], 'runtime_masks_verified': True,
        }))
        return activated
    except (Exception, KeyboardInterrupt):
        # Mixed files fail closed; roll back only the exact assets we installed.
        # Unknown bytes are never overwritten on failure.
        try:
            save(attempt / 'rebind-incomplete.json', encode({'rollback_planned': True}))
        finally:
            restore_exact(old_bundle, candidate)
            old.installed_custody(old_policy)
            verify_after(old, old_policy, before, digest(old_bundle['authority'][0]))
        save(attempt / 'rebind-rollback-complete.json', encode({'old': bundle_hashes(old_bundle)}))
        raise


def restore_exact(old, candidate):
    current = current_bundle()
    require(all(state in (old[name], candidate[name]) for name, state in current.items()),
            'rollback encountered bytes outside the reviewed bundles')
    for name in ('manifest', 'approval', 'authority', 'policy', 'hook', 'program'):
        if current[name] != old[name]:
            replace(RECORD_PATHS[name], current[name], old[name])
    require(current_bundle() == old, 'previous installed bundle was not restored')


def recover_interrupted(attempt):
    require(attempt.parent == BACKUPS and re.fullmatch('pickle-cpu-isolation-[0-9a-f]{32}', attempt.name),
            'invalid protected rebind attempt path')
    directory(attempt)
    require(not (attempt / 'rebind-complete.json').exists()
            and not (attempt / 'rebind-rollback-complete.json').exists(),
            'attempt is already complete')
    old = {name: read(attempt / 'rebind-prior' / name) for name in RECORD_PATHS}
    new = {name: read(attempt / 'rebind-candidate' / name) for name in RECORD_PATHS}
    core = module('recovery_cpu_isolation', PROGRAM, old['program'][0])
    policy = core.validate_config(core.load_json(old['policy'][0]))
    before = core.load_json(read(attempt / 'before.json')[0])
    intent = core.load_json(read(attempt / 'rebind-intent.json')[0])
    require(intent == {'node': policy['node'], 'old': bundle_hashes(old), 'new': bundle_hashes(new),
                       'boot_id': before['boot_id'], 'unchanged_runtime_masks': True},
            'protected rebind intent does not match the recoverable bundle')
    auth = digest(old['authority'][0])
    # A crash may leave the new program and old hook, whose SHA pairing cannot
    # pass full verification. Confirm the same native environment first, then
    # verify the complete old CPU boundary after recovering its exact files.
    core.validate_observation(policy, observe_unchanged(core, policy, before))
    restore_exact(old, new)
    core.installed_custody(policy)
    verify_after(core, policy, before, auth)
    save(attempt / 'rebind-rollback-complete.json', encode({'old': bundle_hashes(old)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-dir', type=Path)
    parser.add_argument('--program-sha256')
    parser.add_argument('--approval', type=Path)
    parser.add_argument('--authority', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--recover-attempt', type=Path)
    args = parser.parse_args()
    require(os.geteuid() == 0, 'root required')
    with upgrade_lock():
        candidate_args = (args.candidate_dir, args.program_sha256, args.approval, args.authority)
        if args.recover_attempt:
            require(not any(candidate_args) and not args.apply, 'recovery accepts only its protected attempt')
            recover_interrupted(args.recover_attempt)
            print(json.dumps({'status': 'previous-bundle-restored'}))
            return
        require(all(candidate_args), 'candidate, digest, approval and authority are required')
        directory(args.candidate_dir)
        old = current_bundle()
        plan = build_plan(old, args.candidate_dir, args.approval, args.authority, args.program_sha256)
        if args.apply:
            result = rebind(old, plan)
            print(json.dumps({'status': 'rebound', 'node': result['node'],
                              'boot_id': result['boot_id'], 'runtime_cpu_boundary_verified': True}))
        else:
            print(json.dumps({'status': 'validated', 'node': plan[3]['node'],
                              'running_kernel': plan[4]['kernel'], 'writes_installed_files': False}))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print('CPU isolation rebind refused or failed; inspect protected upgrade records', file=sys.stderr)
        raise SystemExit(1)
