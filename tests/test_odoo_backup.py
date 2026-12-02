"""Tests for ``scripts/odoo_backup``.

Run with::

    python3 -m unittest tests.test_odoo_backup -v
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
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


class DumpCommandTest(unittest.TestCase):
    def test_int_port_from_config_builds_the_dump_command(self):
        """get_db_internal_port() returns an int; shlex.quote() used to
        fail on it with "expected string object, got 'int'"."""
        script = _load_script()
        manager = script.DumpManager(
            container_name="odoo-acme",
            dump_path="/tmp/dumps/acme.sql",
            db_name="acme",
            db_user="odoo",
            db_host="db-v17",
            db_port=5432,
            copy_to_local_path="/tmp",
            linux_dump_user="dump_user",
            target_pg_major=16,
        )
        with patch.object(manager, "_create_dump_user"), \
                patch.object(manager, "_validate_pg_dump_major_compatibility"), \
                patch.object(manager, "create_dump_folder"), \
                patch.object(script.subprocess, "run") as run, \
                patch("builtins.print"):
            manager.generate_dump()
        self.assertIn("-p 5432 ", run.call_args.args[0][-1])


if __name__ == "__main__":
    unittest.main()
