"""Deterministic release handoffs using the production lock implementations."""
from __future__ import annotations

import os
import errno
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import execution_manage
from tests import test_installer_activation_recovery as recovery_tests


class InstallationLockReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        recovery_tests.InstallerActivationRecoveryTests.setUpClass()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="lock-release-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def successor(self):
        replacement = self.root / "successor"
        replacement.mkdir(mode=0o700)
        (replacement / "pid").write_text(f"{os.getpid()}\n")
        (replacement / "pid").chmod(0o600)
        identity = replacement.stat().st_ino
        # This is the same atomic acquisition used by both production locks.
        os.rename(replacement, self.root / ".install-lock")
        return identity

    def test_python_release_preserves_successor_at_both_release_boundaries(self):
        for boundary in ("fsync", "rmdir"):
            with self.subTest(boundary=boundary):
                lock = execution_manage.InstallationLock(self.root).__enter__()
                actual = getattr(os, boundary)
                successor = []

                def interleave(target, *args, **kwargs):
                    if not successor:
                        if boundary == "fsync":
                            is_lock = os.fstat(target).st_ino == lock.identity[1]
                        else:
                            is_lock = Path(target) == lock.path
                        if is_lock:
                            self.assertFalse((lock.path / "pid").exists())
                            successor.append(self.successor())
                    return actual(target, *args, **kwargs)

                try:
                    with mock.patch.object(os, boundary, side_effect=interleave):
                        lock.__exit__()
                    self.assertIsNone(lock.identity)
                    self.assertEqual(lock.path.stat().st_ino, successor[0])
                    self.assertEqual((lock.path / "pid").read_text(), f"{os.getpid()}\n")
                finally:
                    (lock.path / "pid").unlink(missing_ok=True)
                    lock.path.rmdir()

    def test_shell_release_preserves_successor_at_both_release_boundaries(self):
        hooks = self.root / "hooks"
        hooks.mkdir()
        (hooks / "sitecustomize.py").write_text('''
import os, sys
from pathlib import Path
root = Path(os.environ["LOCK_TEST_ROOT"])
boundary = os.environ["LOCK_TEST_BOUNDARY"]
original = getattr(os, boundary)
replaced = False
def interleave(target, *args, **kwargs):
    global replaced
    lock = root / ".install-lock"
    if not replaced and len(sys.argv) > 1 and sys.argv[1] == "release":
        matches = (os.fstat(target).st_ino == lock.stat().st_ino
                   if boundary == "fsync" else Path(target) == lock)
        if matches:
            assert not (lock / "pid").exists()
            candidate = root / "successor"
            candidate.mkdir(mode=0o700)
            (candidate / "pid").write_text(os.environ["LOCK_TEST_SUCCESSOR_PID"] + "\\n")
            (candidate / "pid").chmod(0o600)
            (root / "successor-inode").write_text(str(candidate.stat().st_ino))
            os.rename(candidate, lock)
            replaced = True
    return original(target, *args, **kwargs)
setattr(os, boundary, interleave)
''')
        for boundary in ("fsync", "rmdir"):
            with self.subTest(boundary=boundary):
                script = recovery_tests.InstallerActivationRecoveryTests()._lock_prefix(self.root)
                result = subprocess.run(["/bin/bash", "-c", script + "\nset -e\nacquire_install_lock\nrelease_install_lock\n"],
                    env={**os.environ, "PYTHONPATH": str(hooks), "LOCK_TEST_ROOT": str(self.root),
                         "LOCK_TEST_BOUNDARY": boundary, "LOCK_TEST_SUCCESSOR_PID": str(os.getpid())},
                    text=True, capture_output=True, timeout=10)
                lock = self.root / ".install-lock"
                try:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(lock.stat().st_ino, int((self.root / "successor-inode").read_text()))
                    self.assertEqual((lock / "pid").read_text(), f"{os.getpid()}\n")
                finally:
                    (lock / "pid").unlink(missing_ok=True)
                    lock.rmdir()

    def test_python_substitution_before_release_is_still_rejected(self):
        lock = execution_manage.InstallationLock(self.root).__enter__()
        lock.path.rename(self.root / "original")
        inode = self.successor()
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            lock.__exit__()
        self.assertEqual(lock.path.stat().st_ino, inode)
        self.assertEqual((lock.path / "pid").read_text(), f"{os.getpid()}\n")

    def test_python_release_accepts_already_retired_path(self):
        lock = execution_manage.InstallationLock(self.root).__enter__()
        fsync = os.fsync
        retired = []

        def retire_after_unlink(fd):
            fsync(fd)
            if not retired and os.fstat(fd).st_ino == lock.identity[1]:
                self.assertFalse((lock.path / "pid").exists())
                lock.path.rmdir()
                retired.append(True)

        with mock.patch.object(os, "fsync", side_effect=retire_after_unlink):
            lock.__exit__()
        self.assertIsNone(lock.identity)
        self.assertFalse(lock.path.exists())

    def test_python_release_still_reports_permission_and_durability_failures(self):
        for operation, error in (("rmdir", errno.EACCES), ("fsync", errno.EIO)):
            with self.subTest(operation=operation):
                lock = execution_manage.InstallationLock(self.root).__enter__()
                with mock.patch.object(os, operation, side_effect=OSError(error, "injected failure")):
                    with self.assertRaises(OSError) as caught:
                        lock.__exit__()
                self.assertEqual(caught.exception.errno, error)
                self.assertIsNotNone(lock.identity)
                (lock.path / "pid").unlink(missing_ok=True)
                lock.path.rmdir()

    def test_python_release_rejects_unexpected_contents_in_same_directory(self):
        lock = execution_manage.InstallationLock(self.root).__enter__()
        rmdir = os.rmdir

        def add_unexpected_file(target, *args, **kwargs):
            (lock.path / "unexpected").touch()
            return rmdir(target, *args, **kwargs)

        with mock.patch.object(os, "rmdir", side_effect=add_unexpected_file):
            with self.assertRaises(OSError) as caught:
                lock.__exit__()
        self.assertIn(caught.exception.errno, (errno.ENOTEMPTY, errno.EEXIST))
        self.assertTrue((lock.path / "unexpected").exists())
