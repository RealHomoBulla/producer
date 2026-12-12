"""clean_copy: a refresh adds the LINKS a copy is missing; a copy resolves one vite."""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools"))
import clean_copy  # noqa: E402


class LinkExtraTest(unittest.TestCase):
    def test_missing_links_are_added_and_existing_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            main, dest = os.path.join(tmp, "main"), os.path.join(tmp, "dest")
            rels = ("packages/web/node_modules", "extra/node_modules")
            for rel in rels:
                os.makedirs(os.path.join(main, rel))
            os.makedirs(os.path.join(dest, rels[0]))  # a real dir already there stays untouched
            with mock.patch.object(clean_copy, "LINKS", rels):
                clean_copy._link_extra(main, dest)
                clean_copy._link_extra(main, dest)  # idempotent
            self.assertFalse(os.path.islink(os.path.join(dest, rels[0])))
            self.assertEqual(os.readlink(os.path.join(dest, rels[1])), os.path.join(main, rels[1]))


class OneViteTest(unittest.TestCase):
    r"""a fresh copy resolves ONE vite — the copy's own root farm — so `tsc` of `packages/web` does not meet two `Plugin` types (the hoisted `vite-plugin-pwa` is typed against the root 7.x, `packages/web/src` saw the nested 6.x)."""

    def _install(self, tmp, root_version, nested_version):
        main, dest = os.path.join(tmp, "main"), os.path.join(tmp, "dest")
        for tree, version in (("node_modules/vite", root_version), ("packages/web/node_modules/vite", nested_version)):
            os.makedirs(os.path.join(main, tree))
            with open(os.path.join(main, tree, "package.json"), "w", encoding="utf-8") as stream:
                stream.write('{"version": "%s"}' % version)
        return main, dest

    def test_the_copy_links_one_vite_and_it_is_the_root_farm(self):
        with tempfile.TemporaryDirectory() as tmp:
            main, dest = self._install(tmp, "7.3.8", "6.4.6")
            clean_copy._link_install(main, dest)
            nested = os.path.join(dest, "packages/web/node_modules/vite")
            self.assertTrue(os.path.islink(nested), "the copy's packages/web vite is a link")
            self.assertEqual(os.readlink(nested), "../../../node_modules/vite")
            self.assertEqual(os.path.realpath(nested), os.path.realpath(os.path.join(main, "node_modules/vite")))
            self.assertEqual(clean_copy._one_vite(dest), [])          # second pass: idempotent, nothing said

    def test_a_copy_that_already_resolves_one_path_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            main, dest = self._install(tmp, "7.3.8", "6.4.6")
            clean_copy._link_install(main, dest)
            nested = os.path.join(dest, "packages/web/node_modules/vite")
            os.unlink(nested)
            os.symlink(os.path.join("..", "..", "..", "node_modules", "vite"), nested)
            self.assertEqual(clean_copy._one_vite(dest), [])

    def test_a_real_install_of_the_copys_own_is_never_replaced_but_is_never_silent(self):
        r"""(EMBER review 7558fd1f87): the link is rightly kept, and the copy's log must still say two vites remain."""
        with tempfile.TemporaryDirectory() as tmp:
            main, dest = self._install(tmp, "7.3.8", "6.4.6")
            clean_copy._link_install(main, dest)
            nested = os.path.join(dest, "packages/web/node_modules/vite")
            os.unlink(nested)
            os.makedirs(nested)                                       # a lane ran `npm ci` in the copy
            self.assertEqual(clean_copy._one_vite(dest), [clean_copy.ONE_VITE_REAL_INSTALL])
            self.assertIn("is a real install; two vites remain", clean_copy.ONE_VITE_REAL_INSTALL)
            self.assertTrue(clean_copy.ONE_VITE_REAL_INSTALL.startswith("WARNING: "))
            self.assertFalse(os.path.islink(nested))

    def test_a_warning_is_not_a_change(self):
        entries = [clean_copy.ONE_VITE_REAL_INSTALL, "packages/web/node_modules/vite -> the copy's root node_modules/vite"]
        self.assertEqual(clean_copy._link_warnings(entries), [clean_copy.ONE_VITE_REAL_INSTALL])
        self.assertEqual(clean_copy._link_changes(entries),
                         ["packages/web/node_modules/vite -> the copy's root node_modules/vite"])
        self.assertEqual(clean_copy._link_changes([clean_copy.ONE_VITE_REAL_INSTALL]), [])

    def test_no_nested_install_means_nothing_to_do(self):
        with tempfile.TemporaryDirectory() as tmp:
            main, dest = self._install(tmp, "7.3.8", "7.3.8")
            shutil.rmtree(os.path.join(main, "packages/web/node_modules/vite"))   # the root pin's layout: one install only
            clean_copy._link_install(main, dest)
            self.assertEqual(clean_copy._one_vite(dest), [])
            self.assertFalse(os.path.lexists(os.path.join(dest, "packages/web/node_modules/vite")))


class SlimPatternsTest(unittest.TestCase):
    def test_cut_keeps_recent_days_and_drops_older(self):
        import datetime
        pats = clean_copy.slim_patterns(datetime.date(2026, 11, 24), keep_days=3)
        self.assertEqual(pats[0], "/*")
        self.assertIn("!/work/agents/reports/**/*2026_11_20*", pats)
        self.assertIn("!/work/agents/reports/**/*2026_10_01*", pats)
        for day in ("2026_11_21", "2026_11_22", "2026_11_23", "2026_11_24"):
            self.assertNotIn(f"!/work/agents/reports/**/*{day}*", pats)
        self.assertTrue(all(p == "/*" or p.startswith("!/work/agents/reports/") for p in pats))

    def test_full_checkout_env_skips(self):
        os.environ["FULL_CHECKOUT"] = "1"
        try:
            self.assertIn("full checkout", clean_copy.slim_worktree("/nonexistent"))
        finally:
            del os.environ["FULL_CHECKOUT"]


if __name__ == "__main__":
    unittest.main()
