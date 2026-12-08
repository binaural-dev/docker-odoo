"""Tests for scripts/server_bootstrap_instances.py (instances.json upsert used
by scripts/server-bootstrap).

Run with::

    python3 -m unittest tests.test_server_bootstrap_instances -v
"""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, ".resources"))

_spec = importlib.util.spec_from_file_location(
    "server_bootstrap_instances",
    os.path.join(REPO_ROOT, "scripts", "server_bootstrap_instances.py"),
)
sbi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sbi)

from generators.config_loader import load_full_config  # noqa: E402


class ServerBootstrapInstancesTest(unittest.TestCase):

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="sbi-")
        self.addCleanup(shutil.rmtree, self.base)
        shutil.copy(os.path.join(REPO_ROOT, "instances.example.jsonc"), self.base)
        repo = os.path.join(self.base, "src", "custom", "acme-19")
        os.makedirs(os.path.join(repo, "client_addons"))
        with open(os.path.join(repo, ".gitmodules"), "w") as f:
            f.write('[submodule "integra-addons"]\n\tpath = integra-addons\n'
                    '[submodule "odoo-venezuela"]\n\tpath = odoo-venezuela \n')

    def _run(self, *extra):
        argv = [
            "--base", self.base, "--repo", "17.0:acme", "--repo", "19.0:acme-19",
            "--port-base", "8080", "--nginx-http-port", "null", "--mailhog-port", "8026",
            *extra,
        ]
        self.assertEqual(sbi.main(argv), 0)
        with open(os.path.join(self.base, "instances.json")) as f:
            return json.load(f)

    def test_fresh_file_has_one_service_and_instance_per_repo(self):
        data = self._run()

        self.assertEqual(set(data["instances"]), {"acme", "acme-19"})
        self.assertEqual(set(data["databases"]), {"acme-pg", "acme-19-pg"})
        self.assertEqual(data["instances"]["acme"]["database"], "acme-pg")
        self.assertEqual(data["databases"]["acme-pg"]["postgres_version"], 16)
        self.assertEqual(data["databases"]["acme-19-pg"]["postgres_version"], 18)
        self.assertNotEqual(data["databases"]["acme-pg"]["port"], data["databases"]["acme-19-pg"]["port"])
        self.assertEqual(data["instances"]["acme"]["external_port"], 8080)
        self.assertEqual(data["instances"]["acme-19"]["external_port"], 8081)
        self.assertIsNone(data["nginx"]["http_port"])
        self.assertEqual(data["mailhog"]["http_port"], 8026)
        self.assertFalse(data["pgadmin"]["enabled"])

    def test_addons_include_enterprise_client_addons_and_submodules(self):
        addons = self._run()["instances"]["acme-19"]["overwrite_odoo_config"]["addons"]
        self.assertEqual(addons, [
            "src/enterprise_v19",
            "src/custom/acme-19",
            "src/custom/acme-19/client_addons",
            "src/custom/acme-19/integra-addons",
            "src/custom/acme-19/odoo-venezuela",
        ])

    def test_result_passes_docker_odoo_validation(self):
        self._run()
        load_full_config(self.base)

    def test_rerun_keeps_ports_and_passwords(self):
        first = self._run()
        second = self._run("--port-base", "9000")
        self.assertEqual(first["instances"], second["instances"])
        self.assertEqual(first["databases"], second["databases"])

    def test_existing_instance_with_other_version_is_an_error(self):
        self._run()
        argv = ["--base", self.base, "--repo", "19.0:acme", "--port-base", "8080"]
        self.assertEqual(sbi.main(argv), 1)

    def _legacy_env(self):
        path = os.path.join(self.base, "legacy.env")
        with open(path, "w") as f:
            f.write("EXTERNAL_PORT_ODOO=90 # Puerto para acceder a Odoo\n"
                    "ODOO_VERSION=17.0\n"
                    "ADMIN_PASSWORD=4.fS'8,x # c\n"
                    "WORKERS=18   # balance\n"
                    "MAX_CRON_THREADS=1\n")
        return path

    def test_legacy_env_keeps_port_password_workers_and_crons(self):
        data = self._run("--legacy-env", self._legacy_env())
        acme, acme19 = data["instances"]["acme"], data["instances"]["acme-19"]

        self.assertEqual(acme["external_port"], 90)
        self.assertEqual(acme19["external_port"], 91)
        self.assertEqual(acme["overwrite_odoo_config"]["admin_password"], "4.fS'8,x")
        self.assertEqual(acme19["overwrite_odoo_config"]["admin_password"], "4.fS'8,x")
        self.assertEqual(acme["overwrite_odoo_config"]["workers"], 18)
        self.assertEqual(acme["overwrite_odoo_config"]["max_cron_threads"], 1)
        self.assertNotIn("workers", acme19["overwrite_odoo_config"])

    def test_without_legacy_the_master_password_is_not_admin(self):
        data = self._run()
        passwords = {i["overwrite_odoo_config"]["admin_password"] for i in data["instances"].values()}
        self.assertEqual(len(passwords), 1)
        self.assertNotIn("admin", passwords)

    def test_generated_compose_has_no_duplicate_volumes(self):
        from generators.compose_generator import generate_compose
        self._run()
        config = load_full_config(self.base)
        path = generate_compose(self.base, config, {"17.0": "D17", "19.0": "D19"})
        with open(path) as f:
            volumes = f.read().split("\nvolumes:\n")[1].split("\nnetworks:")[0].split()
        self.assertEqual(len(volumes), len(set(volumes)))

    def test_migrates_database_named_like_its_instance(self):
        data = self._run()
        data["databases"]["acme"] = data["databases"].pop("acme-pg")
        data["instances"]["acme"]["database"] = "acme"
        with open(os.path.join(self.base, "instances.json"), "w") as f:
            json.dump(data, f)

        fixed = self._run()

        self.assertNotIn("acme", fixed["databases"])
        self.assertEqual(fixed["instances"]["acme"]["database"], "acme-pg")
        self.assertEqual(fixed["databases"]["acme-pg"], data["databases"]["acme"])

    def test_bad_repo_spec_is_an_error(self):
        self.assertEqual(sbi.main(["--base", self.base, "--repo", "acme", "--port-base", "1"]), 1)


if __name__ == "__main__":
    unittest.main()
