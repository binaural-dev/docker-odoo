"""``./odoo update`` never touches a database without an Odoo schema.

A client's own application can keep its database in the same Postgres
service. ``odoo -u <module>`` and ``click-odoo-update --update-all`` on it
don't fail: Odoo initializes itself there (verified 2026-12-11, 134 tables
created next to the client's).

Run with::

    python3 -m unittest tests.test_update_foreign_database -v
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from odoo_cli.core.actions import modules  # noqa: E402


class FakeRunner:
    def __init__(self):
        self.messages = []

    def info(self, msg):
        self.messages.append(("info", msg))

    def warn(self, msg):
        self.messages.append(("warn", msg))

    def error(self, msg):
        self.messages.append(("error", msg))


ODOO_DBS = {"acme-prod": True, "acme-test": True, "enfermeria": False, "unknown": None}


class UpdateForeignDatabaseTest(unittest.TestCase):
    def setUp(self):
        self.runner = FakeRunner()
        self.updated = []
        patchers = [
            mock.patch("odoo_cli.core.instance.is_odoo_database",
                       side_effect=lambda config, instance, db: ODOO_DBS[db]),
            mock.patch("odoo_cli.core.instance.get_databases",
                       return_value=sorted(ODOO_DBS)),
            mock.patch.object(modules, "bash_update_modules",
                              side_effect=self._fake_update),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_update(self, runner, config, instance, db, mods, force_all=False):
        self.updated.append(db)
        return 0

    def test_all_skips_the_foreign_database_and_says_so(self):
        modules.update(self.runner, {}, "acme", "all", "all", force_all=True)
        self.assertEqual(self.updated, ["acme-prod", "acme-test", "unknown"])
        warnings = " ".join(m for level, m in self.runner.messages if level == "warn")
        self.assertIn("enfermeria", warnings)

    def test_named_foreign_database_is_refused(self):
        with self.assertRaises(SystemExit):
            modules.update(self.runner, {}, "acme", "enfermeria", "sale")
        self.assertEqual(self.updated, [])
        self.assertIn("no es una base de Odoo", self.runner.messages[-1][1])

    def test_unverifiable_database_is_not_blocked(self):
        """A failed check (container down) must not block the update: it
        fails on its own if the database is unreachable."""
        modules.update(self.runner, {}, "acme", "unknown", "sale")
        self.assertEqual(self.updated, ["unknown"])


if __name__ == "__main__":
    unittest.main()
