"""Regression tests for the compose/nginx generators.

These guard the isolation-between-deployments fix (2026-07-22): two
docker-odoo checkouts must never collide on a container name or image
tag, and nginx must keep resolving mailhog/pgadmin after their
``container_name:`` was removed.

Run with::

    python3 -m unittest tests.test_compose_generator -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RESOURCES_PATH = os.path.join(REPO_ROOT, ".resources")
if RESOURCES_PATH not in sys.path:
    sys.path.insert(0, RESOURCES_PATH)

from generators.compose_generator import generate_compose  # noqa: E402
from generators.nginx_generator import generate_nginx_config  # noqa: E402


def _sample_config():
    return {
        "odoo_configs": {
            "base": {
                "admin_password": "admin",
                "workers": 1,
            },
        },
        "databases": {
            "v17": {
                "postgres_version": 16,
                "port": 6000,
                "user": "odoo",
                "password": "odoo",
            },
        },
        "instances": {
            "acme": {
                "odoo_version": "17.0",
                "external_port": 8069,
                "database": "v17",
                "odoo_config": "base",
            },
        },
        "mailhog": {"enabled": True, "smtp_port": 1025, "http_port": 8025},
        "pgadmin": {"enabled": True, "port": 5050},
    }


class ComposeGeneratorIsolationTest(unittest.TestCase):
    """No fixed ``container_name:`` and per-checkout image namespacing."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_compose_")
        self.config = _sample_config()
        self.dockerfile_map = {"17.0": ".resources/17.Dockerfile"}

    def _generate(self, base_path=None):
        path = generate_compose(
            base_path or self.tmpdir, self.config, self.dockerfile_map
        )
        with open(path) as f:
            return f.read()

    def test_no_volumes_over_system_libraries(self):
        """/usr/lib holds Odoo itself: a named volume there is filled from
        the image only once and then hides every later build."""
        content = self._generate()

        self.assertNotIn("/usr/lib", content)
        self.assertNotIn("/usr/local/lib", content)
        self.assertNotIn("acme-py3:", content)
        self.assertNotIn("acme-py:", content)
        self.assertIn("acme-web:/var/lib/odoo", content)
        self.assertIn("acme-data:/home/odoo/data", content)

    def test_no_fixed_container_name(self):
        content = self._generate()
        self.assertNotIn(
            "container_name:",
            content,
            "container_name: must stay out of the generated compose — a "
            "fixed name is global to the Docker host and collides between "
            "separate checkouts (this is the exact bug that was fixed).",
        )

    def test_service_names_unaffected(self):
        # Removing container_name: must not touch the *service* keys —
        # those are what docker compose exec/logs/ps resolve by.
        content = self._generate()
        self.assertIn("db-v17:", content)
        self.assertIn("odoo-acme:", content)
        self.assertIn("mailhog:", content)
        self.assertIn("pgadmin:", content)

    def test_image_names_namespaced_per_checkout(self):
        checkout_a = os.path.join(self.tmpdir, "docker-odoo")
        checkout_b = os.path.join(self.tmpdir, "docker-odoo-2")
        os.makedirs(checkout_a, exist_ok=True)
        os.makedirs(checkout_b, exist_ok=True)

        content_a = self._generate(checkout_a)
        content_b = self._generate(checkout_b)

        image_lines_a = {line.strip() for line in content_a.splitlines() if "image: local_odoo" in line}
        image_lines_b = {line.strip() for line in content_b.splitlines() if "image: local_odoo" in line}

        self.assertTrue(image_lines_a, "expected at least one local_odoo image line")
        self.assertEqual(
            set(),
            image_lines_a & image_lines_b,
            "two different checkouts must never produce the same image tag "
            "for the same database/instance key, or a rebuild in one "
            "checkout overwrites the other's local image",
        )


class DevModeCommandFlagTest(unittest.TestCase):
    """`dev_mode` -> `--dev=all` on the command line, never on production."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_compose_devmode_")
        self.dockerfile_map = {"17.0": ".resources/17.Dockerfile"}

    def _generate(self, config):
        path = generate_compose(self.tmpdir, config, self.dockerfile_map)
        with open(path) as f:
            return f.read()

    def _command_line_for(self, content, service="odoo-acme"):
        lines = content.splitlines()
        idx = lines.index(f"  {service}:")
        for line in lines[idx + 1:]:
            if line.strip().startswith("command:"):
                return line.strip()
            if not line.startswith("    "):
                break
        raise AssertionError(f"no command: line found under {service}:")

    def test_dev_mode_off_by_default(self):
        config = _sample_config()
        content = self._generate(config)
        self.assertEqual(self._command_line_for(content), "command: odoo")

    def test_dev_mode_on_appends_flag(self):
        config = _sample_config()
        config["odoo_configs"]["base"]["dev_mode"] = True
        content = self._generate(config)
        self.assertEqual(self._command_line_for(content), "command: odoo --dev=all")

    def test_dev_mode_suppressed_on_production_instance(self):
        config = _sample_config()
        config["odoo_configs"]["base"]["dev_mode"] = True
        config["instances"]["acme"]["production"] = True
        content = self._generate(config)
        self.assertEqual(
            self._command_line_for(content),
            "command: odoo",
            "dev_mode must never reach a production instance's command line, "
            "even if validation is bypassed (e.g. via load_full_config)",
        )


class NoEnabledInstancesTest(unittest.TestCase):
    """Every instance disabled (e.g. after a temporary coverage run) must
    still produce a file docker compose accepts."""

    def test_no_empty_volumes_section(self):
        config = _sample_config()
        config["instances"] = {}
        config["pgadmin"] = {"enabled": False}
        path = generate_compose(
            tempfile.mkdtemp(prefix="test_compose_empty_"), config,
            {"17.0": ".resources/17.Dockerfile"},
        )
        with open(path) as f:
            lines = f.read().splitlines()
        self.assertNotIn("volumes:", lines)
        self.assertIn("services:", lines)


class NginxGeneratorServiceNameTest(unittest.TestCase):
    """nginx must proxy to service names, not the removed container_name."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_nginx_")
        os.makedirs(os.path.join(self.tmpdir, ".resources", "nginx_configs"), exist_ok=True)
        self.config = _sample_config()

    def test_mailhog_and_pgadmin_use_service_names(self):
        path = generate_nginx_config(self.tmpdir, self.config)
        with open(path) as f:
            content = f.read()

        self.assertIn("http://mailhog:8025", content)
        self.assertIn("http://pgadmin:80", content)
        self.assertNotIn("odoo-mailhog", content)
        self.assertNotIn("odoo-pgadmin", content)



class NginxHttpPortTest(unittest.TestCase):
    """``nginx.http_port`` lets two checkouts share a host without both
    binding port 80."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="docker-odoo-test-")
        self.config = _sample_config()

    def _compose(self):
        path = generate_compose(self.tmpdir, self.config, {"17.0": "Dockerfile.17.0"})
        with open(path) as f:
            return f.read()

    def test_defaults_to_port_80(self):
        self.assertIn('"80:80"', self._compose())

    def test_custom_host_port(self):
        self.config["nginx"] = {"http_port": 8090}
        content = self._compose()
        self.assertIn('"8090:80"', content)
        self.assertNotIn('"80:80"', content)

    def test_null_leaves_port_80_unpublished(self):
        self.config["nginx"] = {"http_port": None}
        content = self._compose()
        nginx_block = content.split("  nginx:")[1].split("  pgadmin:")[0]
        self.assertNotIn(':80"', nginx_block)
        self.assertIn('"8069:8069"', nginx_block)

    def test_invalid_port_is_rejected(self):
        for bad in ("80", 0, 70000, True):
            self.config["nginx"] = {"http_port": bad}
            with self.assertRaises(ValueError):
                self._compose()


if __name__ == "__main__":
    unittest.main()
