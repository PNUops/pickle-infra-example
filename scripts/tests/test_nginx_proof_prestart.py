import errno
import importlib.util
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "nginx-proof-prestart.py"
spec = importlib.util.spec_from_file_location("nginx_proof_prestart", path)
prestart = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prestart)


class NginxProofPrestartTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="nginx-proof-", dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.address = self.directory / prestart.PROOF_SOCKET
        if not prestart.UNIX_SOCKETS.exists():
            table = self.directory / "unix-table"
            table.write_bytes(b"Num RefCount Protocol Flags Type St Inode Path\n")
            with_fixture = patch.object(prestart, "UNIX_SOCKETS", table)
            with_fixture.start()
            self.addCleanup(with_fixture.stop)

    def bind(self):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(os.fspath(self.address))
        return listener

    def test_missing_socket_is_a_no_op(self):
        self.assertFalse(prestart.clear_stale_socket(self.directory))
        self.assertFalse(prestart.clear_stale_socket(self.directory / "missing"))

    def test_removes_only_a_stale_socket(self):
        self.bind().close()
        conf = self.directory / "_pickle_reload_proof.conf"
        conf.write_text("keep this configuration\n")
        self.assertTrue(prestart.clear_stale_socket(self.directory))
        self.assertFalse(self.address.exists())
        self.assertEqual(conf.read_text(), "keep this configuration\n")

    def test_rejects_non_socket_and_symlink(self):
        self.address.write_text("keep")
        with self.assertRaisesRegex(RuntimeError, "not an owned Unix socket"):
            prestart.clear_stale_socket(self.directory)
        moved = self.address.with_suffix(".kept")
        self.address.rename(moved)
        self.address.symlink_to(moved)
        with self.assertRaisesRegex(RuntimeError, "not an owned Unix socket"):
            prestart.clear_stale_socket(self.directory)
        self.assertTrue(self.address.is_symlink())
        self.assertEqual(moved.read_text(), "keep")

    def test_refuses_untrusted_directory(self):
        self.directory.chmod(0o777)
        with self.assertRaisesRegex(RuntimeError, "unsafe ownership or permissions"):
            prestart.clear_stale_socket(self.directory)

    def test_keeps_a_listener_even_if_the_kernel_table_does_not_show_it(self):
        listener = self.bind()
        listener.listen()
        with patch.object(prestart, "present_in_unix_table", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "still accepts connections"):
                prestart.clear_stale_socket(self.directory)
        self.assertTrue(self.address.is_socket())

    def test_keeps_a_bound_socket_that_has_not_started_listening(self):
        self.bind()
        if prestart.UNIX_SOCKETS != Path("/proc/net/unix"):
            with prestart.UNIX_SOCKETS.open("ab") as table:
                table.write(b"00 2 0 0 1 01 99 " + os.fsencode(self.address) + b"\n")
        with self.assertRaisesRegex(RuntimeError, "still present in the kernel"):
            prestart.clear_stale_socket(self.directory)
        self.assertTrue(self.address.is_socket())

    def test_keeps_the_socket_if_kernel_table_is_unavailable(self):
        self.bind().close()
        with patch.object(prestart, "UNIX_SOCKETS", self.directory / "missing-unix-table"):
            with self.assertRaises(FileNotFoundError):
                prestart.clear_stale_socket(self.directory)
        self.assertTrue(self.address.is_socket())

    def test_keeps_a_socket_replaced_while_probing(self):
        self.bind().close()
        saved = self.address.with_suffix(".old")

        def replace_during_connect(_client, _address):
            self.address.rename(saved)
            self.bind().close()
            raise OSError(errno.ECONNREFUSED, "connection refused")

        with patch.object(socket.socket, "connect", replace_during_connect):
            with self.assertRaisesRegex(RuntimeError, "changed during inspection"):
                prestart.clear_stale_socket(self.directory)
        self.assertTrue(self.address.is_socket())
        self.assertTrue(saved.is_socket())


if __name__ == "__main__":
    unittest.main()
