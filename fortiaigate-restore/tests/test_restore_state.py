import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from restore_config import portal_settings, RestoreError
from restore_state import DEMO_KEYS, LEGACY_KEYS, migrate, state_file


class RestoreStateTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "checkout"
        self.store = self.home / ".faig" / "restore"
        self.plan = self.root / "demo.yaml"
        for mock in (patch.dict(os.environ, HOME=str(self.home)),
                     patch("restore_state.DEMO_PLAN", self.plan)):
            mock.start()
            self.addCleanup(mock.stop)
        (self.root / "legacy").mkdir(parents=True)
        (self.root / "backups").mkdir()
        (self.root / DEMO_KEYS).write_text("demo")
        (self.root / "legacy" / LEGACY_KEYS).write_text("legacy")
        (self.root / "backups" / "snapshot").write_text("backup")

    def test_migration_and_resume(self):
        self.store.mkdir(parents=True)
        (self.store / DEMO_KEYS).write_text("demo")
        self.assertEqual(migrate(self.root), 3)
        self.assertEqual(migrate(self.root), 0)
        self.assertEqual(state_file(self.plan).read_text(), "demo")
        self.assertEqual((self.store / LEGACY_KEYS).read_text(), "legacy")
        self.assertEqual((self.store / "backups/snapshot").read_text(), "backup")
        for path in self.store.rglob("*"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)

    def test_conflict_preserves_every_source(self):
        self.store.mkdir(parents=True)
        (self.store / LEGACY_KEYS).write_text("other")
        with self.assertRaises(FileExistsError):
            migrate(self.root)
        self.assertEqual((self.store / LEGACY_KEYS).read_text(), "other")
        self.assertTrue((self.root / DEMO_KEYS).exists())
        self.assertTrue((self.root / "backups/snapshot").exists())

    def test_refuse_symlink(self):
        self.store.parent.mkdir()
        self.store.symlink_to(self.root)
        with self.assertRaises(OSError):
            migrate(self.root)
        with self.assertRaises(OSError):
            state_file(self.plan)

    def test_custom_plans_isolated(self):
        first = state_file(self.root / "one.yaml", write=True)
        second = state_file(self.root / "two.yaml")
        self.assertFalse(first.exists())
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, self.store / DEMO_KEYS)
        with self.assertRaisesRegex(OSError, "--migrate"):
            state_file(self.plan, write=True)

    def test_local_portals(self):
        self.store.parent.mkdir()
        config = self.store.parent / "config"
        config.write_text("export ROUTE53_DOMAIN=demo.example.org.\nFAIG_DEMO_ADMIN=me@example.org\n")
        self.assertEqual(portal_settings(), ("https://admin.demo.example.org",
                                             "https://webui.demo.example.org", "me@example.org"))
        config.write_text("ROUTE53_DOMAIN=$(hostname)\nFAIG_DEMO_ADMIN=me@example.org\n")
        with self.assertRaises(RestoreError):
            portal_settings()
