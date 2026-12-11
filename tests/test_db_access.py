"""Tests for read-only access: ``./odoo db-access`` and the published service.

Run with::

    python3 -m unittest tests.test_db_access -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RESOURCES_PATH = os.path.join(REPO_ROOT, ".resources")
for path in (REPO_ROOT, RESOURCES_PATH):
    if path not in sys.path:
        sys.path.insert(0, path)

from generators.compose_generator import generate_compose  # noqa: E402
from generators.config_loader import (  # noqa: E402
    _validate_config,
    _validate_database,
    load_config,
)
from generators.pg_hba_generator import hba_filename, render_hba  # noqa: E402
from odoo_cli.core.actions import db_access as db_access_module  # noqa: E402
from odoo_cli.core.actions.db_access import (  # noqa: E402
    database_grant_sql,
    full_role_sql,
    parse_current_state,
    plan_changes,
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
            self.assertIn("+readonly_access  all  reject", f.read())


class HbaTest(unittest.TestCase):
    def setUp(self):
        users = {
            "ro_acme": {"databases": ["acme-prod"], "allow_cidrs": ["192.168.1.0/24"]},
            "rw_acme": {"databases": ["acme-prod", "acme-test"],
                        "allow_cidrs": ["192.168.1.0/24", "192.168.2.0/24"]},
        }
        self.rules = [
            line.split() for line in render_hba(users).splitlines()
            if line and not line.startswith("#")
        ]

    def test_each_role_only_to_its_databases_over_ssl(self):
        self.assertIn(
            ["hostssl", '"acme-prod"', "ro_acme", "192.168.1.0/24", "scram-sha-256"],
            self.rules,
        )
        for cidr in ("192.168.1.0/24", "192.168.2.0/24"):
            self.assertIn(
                ["hostssl", '"acme-prod","acme-test"', "rw_acme", cidr, "scram-sha-256"],
                self.rules,
            )
        self.assertFalse([r for r in self.rules if r[0] == "host" and r[2] in ("ro_acme", "rw_acme")])

    def test_both_groups_rejected_everywhere_else(self):
        """PUBLIC keeps CONNECT on other databases (enfermería): pg_hba is
        what stops a declared role from reaching them."""
        last_role_line = max(
            i for i, r in enumerate(self.rules) if r[2] in ("ro_acme", "rw_acme")
        )
        for group in ("+readonly_access", "+readwrite_access"):
            reject = self.rules.index(["host", "all", group, "all", "reject"])
            self.assertGreater(reject, last_role_line)

    def test_other_roles_only_from_the_docker_network(self):
        """The app role's password is useless from the client's network."""
        self.assertEqual(self.rules[-2], ["host", "all", "all", "samenet", "scram-sha-256"])
        self.assertEqual(self.rules[-1], ["host", "all", "all", "all", "reject"])

    def test_no_users_rejects_both_groups(self):
        rules = render_hba({})
        self.assertNotIn("hostssl", rules)
        self.assertIn("+readonly_access  all  reject", rules)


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


def _declared_config(db_access=None, **inst_extra):
    config = _config(
        expose_host_port=True, expose_bind_ip="192.168.1.10",
        expose_allow_cidrs=["192.168.1.0/24", "192.168.100.0/24"],
    )
    inst = config["instances"]["acme"]
    inst["overwrite_odoo_config"] = {"db_filter": "^acme"}
    inst["db_user"] = "app_acme"
    inst["db_password"] = "x"
    if db_access is not None:
        inst["db_access"] = db_access
    inst.update(inst_extra)
    return config


class DeclarationValidationTest(unittest.TestCase):
    """The "db_access" block ends up in SQL and pg_hba.conf."""

    def _validate(self, db_access, **inst_extra):
        _validate_config(_declared_config(db_access, **inst_extra))

    def test_valid_declaration(self):
        self._validate({
            "ro_acme": {
                "access": "read_only", "databases": ["acme-prod"],
                "allow_cidrs": ["192.168.1.0/25"], "connection_limit": 10,
                "statement_timeout": "15min", "exclude_tables": ["acme_bank_api"],
            },
            "rw_acme": {"access": "full", "databases": ["acme-prod", "acme-test"]},
        })

    def test_database_of_another_instance_is_rejected(self):
        """enfermería shares the service: it can't be declared by mistake."""
        with self.assertRaisesRegex(ValueError, "no es de esta instancia"):
            self._validate({"rw_acme": {"access": "full", "databases": ["enfermeria"]}})

    def test_networks_must_be_inside_the_service_ones(self):
        with self.assertRaisesRegex(ValueError, "expose_allow_cidrs"):
            self._validate({"ro_acme": {
                "access": "read_only", "databases": ["acme-prod"],
                "allow_cidrs": ["10.0.0.0/8"],
            }})

    def test_needs_a_published_service(self):
        config = _declared_config({"ro_acme": {"access": "read_only", "databases": ["acme-prod"]}})
        del config["databases"]["v19"]["expose_allow_cidrs"]
        with self.assertRaisesRegex(ValueError, "expose_allow_cidrs"):
            _validate_config(config)

    def test_needs_a_fixed_db_filter(self):
        with self.assertRaisesRegex(ValueError, "db_filter"):
            self._validate(
                {"ro_acme": {"access": "read_only", "databases": ["acme-prod"]}},
                overwrite_odoo_config={"db_filter": "%d"},
            )

    def test_role_odoo_already_uses_is_rejected(self):
        for role in ("app_acme", "odoo", "readonly_access"):
            with self.assertRaisesRegex(ValueError, "ya lo usa", msg=role):
                self._validate({role: {"access": "full", "databases": ["acme-prod"]}})

    def test_same_role_in_two_instances_of_one_service(self):
        config = _declared_config({"ro_x": {"access": "read_only", "databases": ["acme-prod"]}})
        config["instances"]["acme2"] = {
            **config["instances"]["acme"], "external_port": 8070,
            "db_user": "app_acme2",
        }
        with self.assertRaisesRegex(ValueError, "una sola instancia"):
            _validate_config(config)

    def test_values_that_would_reach_sql_or_hba_are_rejected(self):
        ok = {"access": "read_only", "databases": ["acme-prod"]}
        for bad in (
            {"Ro-Acme": ok},
            {"ro_acme": {**ok, "access": "admin"}},
            {"ro_acme": {**ok, "databases": []}},
            {"ro_acme": {**ok, "databases": ["acme prod"]}},
            {"ro_acme": {**ok, "connection_limit": "5; DROP"}},
            {"ro_acme": {**ok, "connection_limit": 0}},
            {"ro_acme": {**ok, "statement_timeout": "5min'; --"}},
            {"ro_acme": {**ok, "exclude_tables": ["x; drop table y"]}},
            {"ro_acme": {**ok, "superuser": True}},
            {"rw_acme": {"access": "full", "databases": ["acme-prod"], "statement_timeout": "5min"}},
        ):
            with self.assertRaises(ValueError, msg=bad):
                self._validate(bad)

    def test_old_keys_point_to_the_new_block(self):
        with self.assertRaisesRegex(ValueError, '"db_access"'):
            self._validate(None, read_only_user="ro_acme", read_only_password="x")


class FullRoleSqlTest(unittest.TestCase):
    def setUp(self):
        self.sql = full_role_sql("rw_acme", "pa'ss", "readwrite_access", "app_acme")

    def test_inherits_the_app_role_without_becoming_it(self):
        self.assertIn('GRANT "app_acme" TO "rw_acme" WITH INHERIT TRUE, SET FALSE;', self.sql)
        self.assertIn('GRANT "readwrite_access" TO "rw_acme";', self.sql)

    def test_no_cluster_wide_powers(self):
        self.assertIn("NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION", self.sql)
        self.assertIn("PASSWORD 'pa''ss'", self.sql)

    def test_drops_read_only_session_limits(self):
        self.assertIn('ALTER ROLE "rw_acme" RESET default_transaction_read_only;', self.sql)
        self.assertNotIn("SET default_transaction_read_only = on", self.sql)


class PlanChangesTest(unittest.TestCase):
    def setUp(self):
        self.declared = {
            "ro_acme": {"access": "read_only", "databases": ["acme-prod"]},
            "rw_acme": {"access": "full", "databases": ["acme-prod"], "app_role": "app_acme"},
        }

    def test_state_is_parsed_from_the_catalog_rows(self):
        state = parse_current_state(["ro_acme|readonly_access|acme-prod,acme-test", "ro_old||"])
        self.assertEqual(state["ro_acme"]["databases"], {"acme-prod", "acme-test"})
        self.assertEqual(state["ro_old"], {"memberships": set(), "databases": set()})

    def test_missing_roles_are_created(self):
        changes = plan_changes(self.declared, {})
        self.assertEqual(changes["create"], ["ro_acme", "rw_acme"])
        self.assertEqual(changes["drop"], [])

    def test_applied_declaration_changes_nothing(self):
        current = {
            "ro_acme": {"memberships": {"readonly_access"}, "databases": {"acme-prod"}},
            "rw_acme": {"memberships": {"readwrite_access", "app_acme"}, "databases": {"acme-prod"}},
        }
        changes = plan_changes(self.declared, current)
        self.assertEqual(changes["create"] + changes["update"] + changes["drop"], [])

    def test_database_taken_out_of_the_list_is_revoked(self):
        current = {
            "ro_acme": {"memberships": {"readonly_access"}, "databases": {"acme-prod", "acme-test"}},
        }
        changes = plan_changes({"ro_acme": self.declared["ro_acme"]}, current)
        self.assertEqual(changes["revoke_databases"], {"ro_acme": ["acme-test"]})
        self.assertEqual(changes["update"], ["ro_acme"])

    def test_full_switched_to_read_only_loses_the_app_role(self):
        current = {
            "ro_acme": {"memberships": {"readwrite_access", "app_acme"}, "databases": {"acme-prod"}},
        }
        changes = plan_changes({"ro_acme": self.declared["ro_acme"]}, current)
        self.assertEqual(changes["revoke_memberships"], {"ro_acme": ["app_acme", "readwrite_access"]})

    def test_undeclared_roles_are_dropped(self):
        current = {"ro_old": {"memberships": {"readonly_access"}, "databases": {"acme-prod"}}}
        self.assertEqual(plan_changes({}, current)["drop"], ["ro_old"])


class FakeRunner:
    def __init__(self, confirms=(), texts=()):
        self.messages = []
        self._confirms = list(confirms)
        self._texts = list(texts)

    def info(self, msg):
        self.messages.append(("info", msg))

    def warn(self, msg):
        self.messages.append(("warn", msg))

    def error(self, msg):
        self.messages.append(("error", msg))

    def confirm(self, prompt, default=False):
        return self._confirms.pop(0) if self._confirms else default

    def prompt_text(self, prompt, default=""):
        return self._texts.pop(0) if self._texts else default

    def text(self):
        return "\n".join(m for _, m in self.messages)


class ApplyTest(unittest.TestCase):
    """``./odoo db-access``: the JSON is the source; the database follows."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_db_access_apply_")
        os.makedirs(os.path.join(self.tmpdir, ".resources", "dbconfigs"))
        self.sql = []  # (database, sql) run as bootstrap
        self.current_rows = []
        patches = {
            "_query": self._fake_query,
            "_pg_exec": self._fake_pg_exec,
            "_bootstrap_needs_breakglass": lambda *a: False,
            "_server_version_num": lambda *a: 170000,
        }
        for name, fake in patches.items():
            patcher = mock.patch.object(db_access_module, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_query(self, container, user, password, dbname, sql):
        if "pg_auth_members" in sql:
            return list(self.current_rows)
        if "pg_get_userbyid" in sql:
            return ["acme-prod|app_acme", "enfermeria|enf_owner", "postgres|odoo"]
        raise AssertionError(sql)

    def _fake_pg_exec(self, runner, container, user, password, dbname, sql, check=True):
        self.sql.append((dbname, sql))

    def _write(self, config):
        with open(os.path.join(self.tmpdir, "instances.json"), "w") as f:
            json.dump(config, f)
        return load_config(self.tmpdir)

    def _read(self):
        with open(os.path.join(self.tmpdir, "instances.json")) as f:
            return json.load(f)

    def _apply(self, config, confirms=(True,)):
        runner = FakeRunner(confirms=confirms)
        db_access_module.db_access(runner, config, "acme", self.tmpdir, apply=True)
        return runner

    def test_hand_edited_declaration_is_created_with_a_generated_password(self):
        config = self._write(_declared_config({
            "rw_acme": {"access": "full", "databases": ["acme-prod"]},
        }))
        runner = self._apply(config)

        password = self._read()["instances"]["acme"]["db_access"]["rw_acme"]["password"]
        self.assertEqual(len(password), 24)
        self.assertNotIn(password, runner.text())
        all_sql = "\n".join(sql for _, sql in self.sql)
        self.assertIn('GRANT "app_acme" TO "rw_acme" WITH INHERIT TRUE, SET FALSE;', all_sql)
        self.assertIn('GRANT CONNECT ON DATABASE "acme-prod" TO "rw_acme";', all_sql)
        self.assertNotIn("enfermeria", all_sql)
        self.assertIn("pg_reload_conf", all_sql)
        self.assertIn('ALTER ROLE "odoo" NOLOGIN;', all_sql)
        with open(os.path.join(self.tmpdir, ".resources", "dbconfigs", hba_filename("v19"))) as f:
            self.assertIn('"acme-prod"  rw_acme  192.168.1.0/24', f.read())

    def test_second_apply_keeps_the_password(self):
        config = self._write(_declared_config({
            "ro_acme": {"access": "read_only", "databases": ["acme-prod"], "password": "keep"},
        }))
        self._apply(config)
        self.assertEqual(
            self._read()["instances"]["acme"]["db_access"]["ro_acme"]["password"], "keep"
        )
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "instances.json.bak")))

    def test_undeclared_role_is_dropped_only_after_confirming(self):
        self.current_rows = ["ro_old|readonly_access|acme-prod"]
        config = self._write(_declared_config({}))

        self._apply(config, confirms=(False,))
        self.assertFalse([sql for _, sql in self.sql if "DROP ROLE" in sql])

        self._apply(config, confirms=(True, True))
        dropped = "\n".join(sql for _, sql in self.sql)
        self.assertIn('REASSIGN OWNED BY "ro_old" TO "app_acme";', dropped)
        self.assertIn('DROP ROLE "ro_old";', dropped)

    def test_full_access_refused_while_the_instance_uses_the_superuser(self):
        config = _declared_config({"rw_acme": {"access": "full", "databases": ["acme-prod"],
                                               "password": "x"}})
        del config["instances"]["acme"]["db_user"]
        del config["instances"]["acme"]["db_password"]
        config = self._write(config)
        with self.assertRaises(SystemExit):
            runner = FakeRunner(confirms=(True,))
            try:
                db_access_module.db_access(runner, config, "acme", self.tmpdir, apply=True)
            finally:
                self.assertIn("provision-role", runner.text())
        self.assertEqual(self.sql, [])

    def test_full_access_refused_before_postgres_16(self):
        config = self._write(_declared_config({
            "rw_acme": {"access": "full", "databases": ["acme-prod"], "password": "x"},
        }))
        with mock.patch.object(db_access_module, "_server_version_num", return_value=150000):
            with self.assertRaises(SystemExit):
                self._apply(config)
        self.assertEqual(self.sql, [])

    def test_menu_writes_the_declaration_then_applies(self):
        config = self._write(_declared_config())
        answers = iter(["add", "full"])
        with mock.patch("odoo_cli.core.prompts.prompt_selection",
                        side_effect=lambda *a, **k: next(answers)), \
             mock.patch("odoo_cli.core.instance.list_instance_databases",
                        return_value=["acme-prod"]):
            db_access_module.db_access(FakeRunner(confirms=(True,)), config, "acme", self.tmpdir)

        declared = self._read()["instances"]["acme"]["db_access"]
        self.assertEqual(declared["rw_acme"]["access"], "full")
        self.assertEqual(declared["rw_acme"]["databases"], ["acme-prod"])
        self.assertTrue(os.path.exists(os.path.join(self.tmpdir, "instances.json.bak")))
        self.assertIn('CREATE ROLE "rw_acme" LOGIN', "\n".join(sql for _, sql in self.sql))

    def test_menu_remove_takes_it_out_of_the_json_and_drops_it(self):
        self.current_rows = ["ro_acme|readonly_access|acme-prod"]
        config = self._write(_declared_config({
            "ro_acme": {"access": "read_only", "databases": ["acme-prod"], "password": "x"},
        }))
        answers = iter(["remove", "ro_acme"])
        with mock.patch("odoo_cli.core.prompts.prompt_selection",
                        side_effect=lambda *a, **k: next(answers)):
            db_access_module.db_access(
                FakeRunner(confirms=(True, True)), config, "acme", self.tmpdir
            )

        self.assertNotIn("db_access", self._read()["instances"]["acme"])
        self.assertIn('DROP ROLE "ro_acme";', "\n".join(sql for _, sql in self.sql))

    def test_missing_database_stops_before_any_change(self):
        config = self._write(_declared_config({
            "ro_acme": {"access": "read_only", "databases": ["acme-gone"], "password": "x"},
        }))
        with self.assertRaises(SystemExit):
            self._apply(config)
        self.assertEqual(self.sql, [])


if __name__ == "__main__":
    unittest.main()
