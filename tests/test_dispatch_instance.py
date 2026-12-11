"""Instance actions on a disabled or unknown instance stop with the cause
and the fix instead of a KeyError.

Run with::

    python3 -m unittest tests.test_dispatch_instance -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from argparse import Namespace

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RESOURCES_PATH = os.path.join(REPO_ROOT, ".resources")
if RESOURCES_PATH not in sys.path:
    sys.path.insert(0, RESOURCES_PATH)

from odoo_cli.core import dispatch as dispatch_mod  # noqa: E402

from tests.test_actions import FakeRunner  # noqa: E402
from tests.test_compose_generator import _sample_config  # noqa: E402


class DisabledInstanceTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_dispatch_instance_")
        full = _sample_config()
        full["databases"]["v18"] = dict(full["databases"]["v17"], port=6001)
        full["instances"]["beta"] = dict(
            full["instances"]["acme"], external_port=8070, database="v18",
            enabled=False,
        )
        with open(os.path.join(self.tmpdir, "instances.json"), "w") as f:
            json.dump(full, f)
        # What load_config hands dispatch: enabled instances only.
        self.config = _sample_config()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _remove(self, instance):
        runner = FakeRunner()
        args = Namespace(action="remove", instance=instance, remove_mode=None)
        with self.assertRaises(SystemExit):
            dispatch_mod.dispatch(runner, args, self.config, self.tmpdir)
        return runner.messages[-1][1]

    def test_disabled_instance_says_how_to_enable_it(self):
        message = self._remove("beta")
        self.assertIn("deshabilitada", message)
        self.assertIn("./odoo enable beta", message)

    def test_unknown_instance_lists_the_enabled_ones(self):
        message = self._remove("no-existe")
        self.assertIn("no existe", message)
        self.assertIn("acme", message)


if __name__ == "__main__":
    unittest.main()
