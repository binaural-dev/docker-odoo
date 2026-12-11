"""``scripts/odoo_restore`` drops ``ALTER ... OWNER TO`` before restoring.

Run with::

    python3 -m unittest tests.test_odoo_restore_owner -v
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _load_script():
    loader = importlib.machinery.SourceFileLoader(
        "odoo_restore_script", os.path.join(REPO_ROOT, "scripts", "odoo_restore")
    )
    spec = importlib.util.spec_from_loader("odoo_restore_script", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


DUMP = """CREATE TABLE public.res_partner (id integer, name text);
ALTER TABLE public.res_partner OWNER TO "Boot";
ALTER FUNCTION public.f(text) OWNER TO boot;
ALTER SCHEMA unaccent_schema OWNER TO boot;
COPY public.res_partner (id, name) FROM stdin;
1\tALTER TABLE x OWNER TO y;
\\.
ALTER TABLE ONLY public.res_partner ADD CONSTRAINT res_partner_pkey PRIMARY KEY (id);
"""


class StripOwnerStatementsTest(unittest.TestCase):
    """Since Postgres 16 the instance role can't give objects to the
    bootstrap (no SET ROLE on it): restoring such a dump stopped at the
    first OWNER TO."""

    def setUp(self):
        self.script = _load_script()
        self.tmpdir = tempfile.mkdtemp(prefix="test_restore_owner_")
        self.src = os.path.join(self.tmpdir, "dump.sql")
        self.dst = os.path.join(self.tmpdir, "dump.noowner.sql")
        with open(self.src, "w") as f:
            f.write(DUMP)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _strip(self):
        dropped = self.script.strip_owner_statements(self.src, self.dst)
        with open(self.dst) as f:
            return dropped, f.read()

    def test_owner_statements_are_dropped(self):
        dropped, out = self._strip()
        self.assertEqual(dropped, 3)
        self.assertNotIn("OWNER TO \"Boot\"", out)
        self.assertNotIn("OWNER TO boot", out)

    def test_table_data_and_other_alters_are_kept(self):
        """A row whose text looks like an OWNER TO is data, not a statement."""
        _dropped, out = self._strip()
        self.assertIn("1\tALTER TABLE x OWNER TO y;\n", out)
        self.assertIn("ADD CONSTRAINT res_partner_pkey", out)
        self.assertIn("CREATE TABLE public.res_partner", out)


if __name__ == "__main__":
    unittest.main()
