"""Tests for ``scripts/odoo_backup``.

Run with::

    python3 -m unittest tests.test_odoo_backup -v
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RESOURCES_PATH = os.path.join(REPO_ROOT, ".resources")
if RESOURCES_PATH not in sys.path:
    sys.path.insert(0, RESOURCES_PATH)


def _load_script():
    loader = importlib.machinery.SourceFileLoader(
        "odoo_backup_script", os.path.join(REPO_ROOT, "scripts", "odoo_backup")
    )
    spec = importlib.util.spec_from_loader("odoo_backup_script", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _manager(script, **overrides):
    kwargs = dict(
        container_name="odoo-acme",
        dump_path="/tmp/dumps/acme.sql",
        db_name="acme",
        db_user="odoo",
        db_host="db-v17",
        db_port=5432,
        copy_to_local_path="/tmp/acme.sql",
        linux_dump_user="dump_user",
    )
    kwargs.update(overrides)
    return script.DumpManager(**kwargs)


class ExternalPostgresDumpTest(unittest.TestCase):
    def test_int_port_from_config_builds_the_dump_command(self):
        """get_db_internal_port() returns an int; shlex.quote() used to
        fail on it with "expected string object, got 'int'"."""
        script = _load_script()
        manager = _manager(script)
        with patch.object(manager, "_create_dump_user"), \
                patch.object(manager, "create_dump_folder"), \
                patch.object(script.subprocess, "run") as run, \
                patch("builtins.print"):
            manager.generate_dump()
        self.assertEqual(run.call_count, 1, "nothing is installed before dumping")
        self.assertIn("-p 5432 ", run.call_args.args[0][-1])


class ManagedPostgresDumpTest(unittest.TestCase):
    def setUp(self):
        self.script = _load_script()
        self.tmpdir = tempfile.mkdtemp(prefix="test_odoo_backup_")
        self.local = os.path.join(self.tmpdir, "db", "dump.sql")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _dump(self, returncode=0, stderr=b""):
        manager = _manager(
            self.script, copy_to_local_path=self.local,
            db_service="db-v17", db_password="secret",
        )

        def fake_run(cmd, stdout=None, **kwargs):
            stdout.write(b"-- dump")
            return subprocess.CompletedProcess(cmd, returncode, stderr=stderr)

        with patch.object(self.script.subprocess, "run", side_effect=fake_run) as run, \
                patch("builtins.print"):
            try:
                manager.generate_dump()
                manager.copy_dump_to_local()
            finally:
                self.run_mock = run

    def test_dump_runs_in_the_postgres_container(self):
        self._dump()
        cmd = self.run_mock.call_args.args[0]
        self.assertEqual(self.run_mock.call_count, 1, "no dump user, folder, copy or install")
        self.assertIn("db-v17", cmd)
        self.assertNotIn("odoo-acme", cmd)
        self.assertEqual(cmd[cmd.index("db-v17") + 1], "pg_dump")
        self.assertEqual(self.run_mock.call_args.kwargs["env"]["PGPASSWORD"], "secret")
        with open(self.local, "rb") as f:
            self.assertEqual(f.read(), b"-- dump")

    def test_failed_dump_leaves_no_partial_file(self):
        with self.assertRaises(RuntimeError) as ctx:
            self._dump(returncode=1, stderr=b"pg_dump: error: connection refused\n")
        self.assertIn("connection refused", str(ctx.exception))
        self.assertFalse(os.path.exists(self.local))


class TargetMajorTest(unittest.TestCase):
    def setUp(self):
        self.check = _load_script().target_major_problem

    def test_older_target_is_refused(self):
        problem = self.check("15", 18)
        self.assertIn("PostgreSQL 18", problem)

    def test_same_or_newer_target_is_fine(self):
        self.assertIsNone(self.check("18", 18))
        self.assertIsNone(self.check("19", 18))

    def test_no_target_is_fine(self):
        self.assertIsNone(self.check(None, 18))


if __name__ == "__main__":
    unittest.main()
