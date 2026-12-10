"""Tests for read-only access: ``./odoo db-access`` and the published service.

Run with::

    python3 -m unittest tests.test_db_access -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RESOURCES_PATH = os.path.join(REPO_ROOT, ".resources")
for path in (REPO_ROOT, RESOURCES_PATH):
    if path not in sys.path:
        sys.path.insert(0, path)

from generators.compose_generator import generate_compose  # noqa: E402
from generators.config_loader import (  # noqa: E402
    _validate_database,
    _validate_read_only_settings,
)
from generators.pg_hba_generator import hba_filename, render_hba  # noqa: E402
from odoo_cli.core.actions.db_access import (  # noqa: E402
    database_grant_sql,
    role_sql,
)


def _config(**db_extra):
    db = {"postgres_version": 18, "port": 5432, "user": "odoo", "password": "odoo"}
    db.update(db_extra)
    return {
        "odoo_configs": {"base": {"admin_password": "admin", "workers": 1}},
        "databases": {"v19": db},
        "instances": {
            "acme": {
                "odoo_version": "19.0",
                "external_port": 8069,
                "database": "v19",
                "odoo_config": "base",
            },
        },
    }


class PublishedServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_db_access_")
        os.makedirs(os.path.join(self.tmpdir, ".resources", "dbconfigs"))

    def _db_block(self, config):
        path = generate_compose(self.tmpdir, config, {"19.0": "x.Dockerfile"})
        with open(path) as f:
            lines = f.read().splitlines()
        start = lines.index("  db-v19:")
        end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("  ") and not lines[i].startswith("    "))
        return "\n".join(lines[start:end])

    def test_not_published_by_default(self):
        block = self._db_block(_config())
        self.assertNotIn("ports:", block)
        self.assertNotIn("ssl=on", block)

    def test_bound_to_one_address(self):
        block = self._db_block(_config(expose_host_port=True, expose_bind_ip="192.168.1.10"))
        self.assertIn('- "192.168.1.10:5432:5432"', block)

    def test_allowed_networks_get_their_hba_and_ssl(self):
        config = _config(
            expose_host_port=True, expose_allow_cidrs=["192.168.1.0/24"],
            config="postgresql.small.conf",
        )
        block = self._db_block(config)
        self.assertIn("config_file=/etc/postgres/dbconfigs/postgresql.small.conf", block)
        self.assertIn(f"hba_file=/etc/postgres/dbconfigs/{hba_filename('v19')}", block)
        self.assertIn('"ssl=on"', block)
        hba = os.path.join(self.tmpdir, ".resources", "dbconfigs", hba_filename("v19"))
        with open(hba) as f:
            self.assertIn("192.168.1.0/24", f.read())


class HbaTest(unittest.TestCase):
    def setUp(self):
        self.rules = [
            line.split() for line in render_hba(["192.168.1.0/24"]).splitlines()
            if line and not line.startswith("#")
        ]

    def test_read_only_group_only_over_ssl_from_allowed_networks(self):
        self.assertIn(
            ["hostssl", "all", "+readonly_access", "192.168.1.0/24", "scram-sha-256"],
            self.rules,
        )
        self.assertIn(["host", "all", "+readonly_access", "all", "reject"], self.rules)

    def test_other_roles_only_from_the_docker_network(self):
        """The app role's password is useless from the client's network."""
        self.assertEqual(self.rules[-2], ["host", "all", "all", "samenet", "scram-sha-256"])
        self.assertEqual(self.rules[-1], ["host", "all", "all", "all", "reject"])
        ssl_line = self.rules.index(
            ["hostssl", "all", "+readonly_access", "192.168.1.0/24", "scram-sha-256"]
        )
        self.assertLess(ssl_line, self.rules.index(self.rules[-2]))


class ExposureValidationTest(unittest.TestCase):
    def _validate(self, **extra):
        _validate_database("v19", _config(**extra)["databases"]["v19"])

    def test_valid_settings(self):
        self._validate(
            expose_host_port=True, expose_bind_ip="192.168.1.10",
            expose_allow_cidrs=["192.168.1.0/24", "192.168.2.0/24"],
        )

    def test_requires_a_published_port(self):
        with self.assertRaisesRegex(ValueError, "expose_host_port"):
            self._validate(expose_allow_cidrs=["192.168.1.0/24"])

    def test_rejects_a_bad_network(self):
        """A typo would otherwise reach pg_hba.conf and keep Postgres down."""
        with self.assertRaisesRegex(ValueError, "192.168.1/24"):
            self._validate(expose_host_port=True, expose_allow_cidrs=["192.168.1/24"])

    def test_rejects_a_bad_bind_ip(self):
        with self.assertRaisesRegex(ValueError, "expose_bind_ip"):
            self._validate(expose_host_port=True, expose_bind_ip="svrodoo")


class GrantSqlTest(unittest.TestCase):
    def setUp(self):
        self.sql = database_grant_sql("ro_acme", ["app_acme", "AbC123"])

    def test_select_only_plus_future_tables_of_each_owner(self):
        self.assertIn('GRANT SELECT ON ALL TABLES IN SCHEMA public TO "ro_acme";', self.sql)
        for owner in ("app_acme", "AbC123"):
            self.assertIn(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}" IN SCHEMA public '
                f'GRANT SELECT ON TABLES TO "ro_acme";',
                self.sql,
            )
        self.assertNotRegex(self.sql, r"GRANT (INSERT|UPDATE|DELETE|ALL)")

    def test_usage_on_every_schema(self):
        """Odoo's unaccent wrapper lives in unaccent_schema: with USAGE on
        public only, even count(*) on a table failed on svrodoo."""
        self.assertIn("GRANT USAGE ON SCHEMA %I TO %I", self.sql)
        self.assertNotIn("GRANT USAGE ON SCHEMA public", self.sql)

    def test_secret_tables_and_columns_are_closed(self):
        for table in ("ir_config_parameter", "res_users_apikeys", "payment_provider"):
            self.assertIn(f"'{table}'", self.sql)
        self.assertIn("NOT IN ('password', 'totp_secret')", self.sql)


class RoleSqlTest(unittest.TestCase):
    def test_read_only_limited_and_in_the_hba_group(self):
        sql = role_sql("ro_acme", "pa'ss", "readonly_access")
        self.assertIn("PASSWORD 'pa''ss'", sql)
        self.assertIn("CONNECTION LIMIT 5", sql)
        self.assertIn('ALTER ROLE "ro_acme" SET default_transaction_read_only = on;', sql)
        self.assertIn("statement_timeout = '5min'", sql)
        self.assertIn('GRANT "readonly_access" TO "ro_acme";', sql)
        self.assertNotIn("SUPERUSER ", sql.replace("NOSUPERUSER", ""))


class ConfigurableTest(unittest.TestCase):
    """Per-instance limits and extra hidden tables (instances.json)."""

    def test_limits_reach_the_role(self):
        sql = role_sql("ro_acme", "x", "readonly_access", 20, "30min")
        self.assertIn("CONNECTION LIMIT 20", sql)
        self.assertIn("statement_timeout = '30min'", sql)

    def test_extra_tables_are_closed_too(self):
        sql = database_grant_sql("ro_acme", ["app_acme"], ["acme_bank_api"])
        self.assertIn("'acme_bank_api'", sql)
        self.assertIn("'ir_config_parameter'", sql)

    def test_valid_settings(self):
        _validate_read_only_settings("acme", {
            "read_only_connection_limit": 10,
            "read_only_statement_timeout": "15min",
            "read_only_exclude_tables": ["acme_bank_api"],
        })

    def test_values_that_would_reach_sql_are_rejected(self):
        for bad in (
            {"read_only_connection_limit": "5; DROP"},
            {"read_only_connection_limit": 0},
            {"read_only_statement_timeout": "5min'; --"},
            {"read_only_exclude_tables": ["x; drop table y"]},
            {"read_only_exclude_tables": "acme_bank_api"},
        ):
            with self.assertRaises(ValueError, msg=bad):
                _validate_read_only_settings("acme", bad)


if __name__ == "__main__":
    unittest.main()
