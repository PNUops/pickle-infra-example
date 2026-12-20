#!/usr/bin/env python3
"""Prepare the proxy agent's Unix listener for a cold nginx start."""

import errno
import os
from pathlib import Path
import socket
import stat
import sys


PROOF_DIRECTORY = Path("/etc/nginx/pickle.d")
PROOF_SOCKET = "_pickle_reload_proof.sock"
UNIX_SOCKETS = Path("/proc/net/unix")


def inode(info):
    return info.st_dev, info.st_ino


def present_in_unix_table(address):
    with UNIX_SOCKETS.open("rb") as table:
        header = table.readline().split()
        if not header or header[-1] != b"Path":
            raise RuntimeError("cannot read the kernel Unix socket table")
        for row in table:
            fields = row.rstrip(b"\n").split(None, 7)
            if len(fields) == 8 and fields[-1] == os.fsencode(address):
                return True
    return False


def clear_stale_socket(directory):
    try:
        parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        directory_info = os.fstat(parent)
        if directory_info.st_uid != os.geteuid() or directory_info.st_mode & 0o022:
            raise RuntimeError("the nginx proof directory has unsafe ownership or permissions")
        try:
            original = os.stat(PROOF_SOCKET, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISSOCK(original.st_mode) or original.st_uid != os.geteuid():
            raise RuntimeError("the nginx proof path is not an owned Unix socket")

        address = directory / PROOF_SOCKET
        # A bound socket can refuse connect before it starts listening.
        if present_in_unix_table(address):
            raise RuntimeError("the nginx proof socket is still present in the kernel")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            try:
                client.connect(os.fspath(address))
            except OSError as error:
                if error.errno != errno.ECONNREFUSED:
                    raise
            else:
                raise RuntimeError("the nginx proof socket still accepts connections")

        current = os.stat(PROOF_SOCKET, dir_fd=parent, follow_symlinks=False)
        if (inode(current) != inode(original)
                or current.st_uid != original.st_uid
                or not stat.S_ISSOCK(current.st_mode)
                or inode(os.stat(directory, follow_symlinks=False)) != inode(directory_info)
                or present_in_unix_table(address)):
            raise RuntimeError("the nginx proof socket or directory changed during inspection")
        os.unlink(PROOF_SOCKET, dir_fd=parent)
        return True
    finally:
        os.close(parent)


def main():
    try:
        if clear_stale_socket(PROOF_DIRECTORY):
            print("Removed the stale nginx reload proof socket")
    except (OSError, RuntimeError) as error:
        print(f"nginx reload proof pre-start: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
