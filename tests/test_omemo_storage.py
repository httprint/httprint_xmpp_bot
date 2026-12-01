import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from omemo.storage import StorageException
from omemo.identity_key_pair import IdentityKeyPair

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from app import SqliteOmemoStorage


class SqliteOmemoStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data_dir = Path(self.directory.name) / "data"

    async def test_store_load_delete_and_reopen(self):
        storage = SqliteOmemoStorage(self.data_dir)
        self.assertTrue((await storage.load("missing")).is_nothing)
        await storage.store("empty", None)
        self.assertTrue((await storage.load("empty")).is_just)
        self.assertIsNone((await storage.load("empty")).from_just())
        original = {"nested": [1, {"value": "test"}]}
        await storage.store("key", original)
        original["nested"].append("changed")
        value = (await storage.load("key")).from_just()
        self.assertEqual(value, {"nested": [1, {"value": "test"}]})
        value["nested"].append("changed")
        reopened = SqliteOmemoStorage(self.data_dir)
        self.assertEqual((await reopened.load("key")).from_just(), {"nested": [1, {"value": "test"}]})
        await reopened.store("key", "updated")
        self.assertEqual((await storage.load("key")).from_just(), "updated")
        await storage.delete("key")
        await storage.delete("missing")
        self.assertTrue((await reopened.load("key")).is_nothing)

    async def test_new_identity_survives_storage_restart(self):
        first = await IdentityKeyPair.get(SqliteOmemoStorage(self.data_dir))
        second = await IdentityKeyPair.get(SqliteOmemoStorage(self.data_dir))
        self.assertEqual(bytes(first.identity_key), bytes(second.identity_key))

    async def test_concurrent_writes_and_permissions(self):
        storage = SqliteOmemoStorage(self.data_dir)
        await asyncio.gather(*(storage.store(f"device/{i}", i) for i in range(50)))
        reopened = SqliteOmemoStorage(self.data_dir)
        for i in range(50):
            self.assertEqual((await reopened.load(f"device/{i}")).from_just(), i)
        self.assertEqual(self.data_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(storage.storage_path.stat().st_mode & 0o777, 0o600)
        with sqlite3.connect(storage.storage_path) as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    async def test_database_symlink_is_rejected(self):
        self.data_dir.mkdir()
        target = self.data_dir / "target"
        target.write_text("unchanged", encoding="utf-8")
        (self.data_dir / "omemo.sqlite3").symlink_to(target)
        with self.assertRaises(OSError):
            SqliteOmemoStorage(self.data_dir)
        self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")

    async def test_invalid_existing_database_is_not_reinitialized(self):
        self.data_dir.mkdir()
        path = self.data_dir / "omemo.sqlite3"
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE unrelated (key TEXT)")
        with self.assertRaisesRegex(ValueError, "version"):
            SqliteOmemoStorage(self.data_dir)
        with sqlite3.connect(path) as connection:
            self.assertEqual(
                connection.execute("SELECT name FROM sqlite_master WHERE name='unrelated'").fetchone()[0],
                "unrelated",
            )

    async def test_storage_errors_are_reported(self):
        storage = SqliteOmemoStorage(self.data_dir)
        with patch.object(storage, "_store_sync", side_effect=sqlite3.OperationalError("disk failure")):
            with self.assertRaises(StorageException):
                await storage.store("key", "value")
        self.assertTrue((await storage.load("key")).is_nothing)
        with patch.object(storage, "_delete_sync", side_effect=sqlite3.OperationalError("disk failure")):
            with self.assertRaises(StorageException):
                await storage.delete("key")
        with patch.object(storage, "_load_sync", side_effect=sqlite3.OperationalError("disk failure")):
            with self.assertRaises(StorageException):
                await storage.load("key")

    async def test_missing_database_does_not_create_new_identity(self):
        storage = SqliteOmemoStorage(self.data_dir)
        os.unlink(storage.storage_path)
        with self.assertRaises(StorageException):
            await storage.store("key", "value")
        self.assertFalse(storage.storage_path.exists())


if __name__ == "__main__":
    unittest.main()
