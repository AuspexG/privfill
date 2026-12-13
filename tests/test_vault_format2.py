"""Vault format 2 and the migration from format 1 (issue #30).

Covers the three things a review checks first: an old vault comes back intact (and its backup can
be restored), two processes unlocking an old vault for the first time at once migrate it once, and
coordinates, order and preferred marks cannot be moved between items unnoticed.

Fake data only. Every vault lives in a temporary directory, HOME points into it, and the person's
own data directory, vault and keyring are never touched.
"""
import errno
import glob
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from format1 import FIXTURE, fixture, write_format1  # noqa: E402
from privfill.keyring import FakeService, KeyringUnlock  # noqa: E402
from privfill.manager import Manager  # noqa: E402
from privfill.store import Damaged  # noqa: E402
from privfill import atomic as atomic_module  # noqa: E402
from privfill import vault as vault_module  # noqa: E402
from privfill.store import StoreError  # noqa: E402
from privfill.vault import (BACKUP_DIR, NOT_MIGRATED, SELF, SUBJECT, Ambiguous, PassphraseUnlock,  # noqa: E402
                            VaultStore, canonical)

TOOL = os.path.join(ROOT, "privfill.py")
PASSPHRASE, ITEMS, TAG, TAG_PARTS = fixture()
VALUES = {n: v for n, _, v in ITEMS}
LONG_VALUES = [v for v in VALUES.values() if len(v) > 5]
FIXTURE_VERSION = 11


class Asker:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def __call__(self, kind):
        self.asked.append(kind)
        return self.answers.pop(0) if self.answers else None


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home)
        patch = mock.patch.dict(os.environ, {"HOME": self.home})
        patch.start()
        self.addCleanup(patch.stop)
        self.path = os.path.join(self.dir, "store", "vault.json")
        self.keyring = os.path.join(self.dir, "keyring.json")

    def tearDown(self):
        self.tmp.cleanup()

    def copy_fixture(self):
        os.makedirs(os.path.dirname(self.path), mode=0o700)
        shutil.copyfile(os.path.join(FIXTURE, "old-vault.json"), self.path)
        os.chmod(self.path, 0o600)
        shutil.copyfile(os.path.join(FIXTURE, "keyring.json"), self.keyring)
        with open(self.path, "rb") as f:
            return f.read()

    def store(self, *answers, history=True, keyring=False):
        self.asker = Asker(*(answers or (PASSPHRASE,)))
        methods = [PassphraseUnlock(self.asker, cost=2 ** 10)]
        if keyring:
            methods.insert(0, KeyringUnlock(FakeService(self.keyring)))
        return VaultStore(self.path, methods, history=history)

    def raw(self):
        with open(self.path, encoding="utf8") as f:
            return f.read()

    def vault(self):
        return json.loads(self.raw())

    def bytes(self):
        with open(self.path, "rb") as f:
            return f.read()

    def assert_no_value(self, text):
        for value in LONG_VALUES + [PASSPHRASE]:
            self.assertNotIn(value, text)


class TestMigration(Case):
    def test_a_format_1_vault_migrates_on_first_unlock_and_every_value_comes_back(self):
        old = json.loads(self.copy_fixture())
        store = self.store()
        for name, _, value in ITEMS:
            self.assertEqual(store.read(name), value, name)
        vault = self.vault()
        self.assertEqual(vault["privfill_vault"], 2)
        self.assertEqual((vault["id"], vault["unlock"]), (old["id"], old["unlock"]))  # no key was rewrapped
        self.assertEqual(vault["version"], FIXTURE_VERSION + 1)
        self.assertEqual(vault["dimensions"], [{"name": SUBJECT, "kind": "subject", "hidden": True}])
        self.assertEqual([s["id"] for s in vault["subjects"]], [SELF])
        self.assertEqual([(i["attribute"], i["type"], i["updated"], i.get("sensitivity")) for i in vault["items"]],
                         [(i["name"], i["type"], i["updated"], i.get("sensitivity")) for i in old["items"]])
        for i in vault["items"]:
            self.assertEqual((i["coords"], i["order"], i["preferred"]), ({}, 1, False))
            self.assertEqual(store._hidden(vault, i), {SUBJECT: SELF})
        self.assertEqual(len({i["id"] for i in vault["items"]}), len(ITEMS))
        self.assertIn("upgraded to format 2", store.notice)
        self.assertIn(f"restore {FIXTURE_VERSION}", store.notice)
        self.assert_no_value(store.notice + self.raw())

    def test_names_types_levels_and_methods_are_the_same_after_migration(self):
        self.copy_fixture()
        before = self.store()
        listed = (before.names(), before.entries(), before.levels(), before.methods())
        self.assertEqual(self.vault()["privfill_vault"], 1, "listing needs no unlock and must not migrate")
        after = self.store()
        after.read("name")
        self.assertEqual(self.vault()["privfill_vault"], 2)
        self.assertEqual((after.names(), after.entries(), after.levels(), after.methods()), listed)
        self.assertEqual(after.levels()["email"], "high")  # a raised level survives

    def test_listing_and_backups_do_not_touch_a_format_1_vault(self):
        original = self.copy_fixture()
        store = self.store()
        store.names(), store.entries(), store.levels(), store.methods(), store.backups(), store.dimensions()
        self.assertEqual(self.bytes(), original)
        self.assertEqual(self.asker.asked, [])

    def test_the_keyring_still_unlocks_a_migrated_vault(self):
        self.copy_fixture()
        store = self.store(keyring=True)
        self.assertEqual(store.read("phone"), VALUES["phone"])
        self.assertEqual(self.asker.asked, [], "the keyring entry made before format 2 still opens the vault")
        self.assertEqual(self.vault()["privfill_vault"], 2)
        self.assertEqual(self.store(keyring=True).read("地址"), VALUES["地址"])

    def test_grants_tagged_before_the_migration_still_check(self):
        self.copy_fixture()
        store = self.store()
        self.assertTrue(store.check_tag(TAG, *TAG_PARTS))
        self.assertEqual(self.vault()["privfill_vault"], 2)
        self.assertFalse(store.check_tag(TAG, "output", "other.txt"))

    def test_writing_to_a_format_1_vault_migrates_it_first(self):
        self.copy_fixture()
        store = self.store()
        self.assertTrue(store.write("phone", "13900139000", "phone"))
        self.assertFalse(store.write("city", "Example Town"))
        fresh = self.store()
        self.assertEqual((fresh.read("phone"), fresh.read("city"), fresh.read("name")),
                         ("13900139000", "Example Town", VALUES["name"]))
        self.assertEqual(self.vault()["version"], FIXTURE_VERSION + 3)
        self.assertEqual(fresh.levels()["email"], "high")
        self.assertTrue(fresh.delete("city"))
        self.assertIsNone(self.store().read("city"))

    def test_a_vault_from_before_seals_and_unlock_lists_migrates_too(self):
        """Format 1 files written by the earliest vault versions: one unlock entry, no seal, no version."""
        unlock = PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10)
        write_format1(self.path, ITEMS, unlock)
        vault = self.vault()
        vault["unlock"] = vault["unlock"][0]
        del vault["seal"], vault["version"]
        with open(self.path, "w", encoding="utf8") as f:
            json.dump(vault, f)
        store = self.store()
        self.assertEqual([store.read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])
        self.assertEqual((self.vault()["privfill_vault"], self.vault()["version"]), (2, 1))

    def test_items_written_by_the_independent_format_1_writer_migrate(self):
        unlock = PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10)
        write_format1(self.path, ITEMS, unlock, levels={"name": "high"})
        store = self.store()
        self.assertEqual([store.read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])
        self.assertEqual(store.levels()["name"], "high")

    def test_a_vault_that_does_not_read_back_the_same_is_not_migrated(self):
        original = self.copy_fixture()
        real = VaultStore._encrypt_item

        def wrong(self, vault, key, entry, value, hidden):
            real(self, vault, key, entry, value + ("x" if entry["attribute"] == "phone" else ""), hidden)

        with mock.patch.object(VaultStore, "_encrypt_item", wrong):
            with self.assertRaises(Damaged) as caught:
                self.store().read("name")
        self.assertIn("nothing was changed", str(caught.exception))
        self.assert_no_value(str(caught.exception))
        self.assertEqual(self.bytes(), original)
        self.assertEqual(glob.glob(os.path.join(self.dir, "store", BACKUP_DIR, "*")), [])

    def test_a_tampered_format_1_vault_is_refused_not_migrated(self):
        """The migration seals what it writes; it must never seal over a change it did not check."""
        self.copy_fixture()
        for change in (lambda v: v["items"][3].update(name="mobile"),
                       lambda v: v["items"][0].update(sensitivity="low"),
                       lambda v: v["items"].pop(),
                       lambda v: v["items"][1].update(ciphertext=v["items"][2]["ciphertext"])):
            shutil.copyfile(os.path.join(FIXTURE, "old-vault.json"), self.path)
            vault = self.vault()
            change(vault)
            with open(self.path, "w", encoding="utf8") as f:
                json.dump(vault, f)
            tampered = self.bytes()
            with self.assertRaises(Damaged) as caught:
                self.store().read("name")
            self.assert_no_value(str(caught.exception))
            self.assertEqual(self.bytes(), tampered)
            self.assertEqual(self.vault()["privfill_vault"], 1)

    def test_a_backup_file_is_read_in_format_1_without_being_rewritten(self):
        """A manager export from before format 2 is imported as it is; the file is left alone."""
        original = self.copy_fixture()
        backup = self.store(history=False)
        self.assertEqual([backup.read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])
        self.assertEqual(self.bytes(), original)

        target = VaultStore(os.path.join(self.dir, "other", "vault.json"),
                            PassphraseUnlock(lambda kind: "another 口令", cost=2 ** 10), history=True)
        added, replaced = Manager(target, lambda: PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10)) \
            .import_(self.path, lambda names: False)
        self.assertEqual((added, replaced), (len(ITEMS), 0))
        self.assertEqual(self.bytes(), original)
        self.assertEqual([target.read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])

    def test_a_vault_from_a_newer_version_is_refused_by_name(self):
        self.copy_fixture()
        vault = self.vault()
        vault["privfill_vault"] = 3
        with open(self.path, "w", encoding="utf8") as f:
            json.dump(vault, f)
        with self.assertRaises(Damaged) as caught:
            self.store().names()
        self.assertIn("newer format", str(caught.exception))


class TestRestoringTheOldVault(Case):
    def migrate(self):
        original = self.copy_fixture()
        store = self.store()
        store.read("name")
        return original, store

    def pinned_path(self):
        return os.path.join(self.dir, "store", BACKUP_DIR, f"vault-{FIXTURE_VERSION}-format1.json")

    def test_the_format_1_file_is_kept_byte_for_byte_and_never_rotated_away(self):
        original, store = self.migrate()
        with open(self.pinned_path(), "rb") as f:
            self.assertEqual(f.read(), original)
        self.assertEqual(os.stat(self.pinned_path()).st_mode & 0o777, 0o600)
        for i in range(8):  # more saves than backups are kept
            store.write("counter", str(i))
        self.assertTrue(os.path.exists(self.pinned_path()))
        self.assertIn(FIXTURE_VERSION, [v for v, _, _ in store.backups()])
        self.assertEqual(store.pinned(), {FIXTURE_VERSION})
        self.assertEqual(len(store.backups()), 6)  # five rotated ones and the pinned one

    def test_the_pre_migration_backup_restores_as_format_1(self):
        original, store = self.migrate()
        store.write("written after", "Later Value")
        newest = self.vault()["version"]
        self.assertEqual(self.store().restore(FIXTURE_VERSION), len(ITEMS))
        restored = self.vault()
        self.assertEqual(restored["privfill_vault"], 1)
        self.assertEqual(restored["items"], json.loads(original)["items"])
        self.assertGreater(restored["version"], newest)  # not mistaken for a rollback
        # An earlier privfill can read it: the format 1 seal is intact (checked here without migrating).
        old_reader = self.store(history=False)
        self.assertEqual([old_reader.read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])
        self.assertEqual(self.vault()["privfill_vault"], 1)
        # This version migrates it again on the next unlock, and what was written after is gone.
        again = self.store()
        self.assertEqual([again.read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])
        self.assertIsNone(again.read("written after"))
        self.assertEqual(self.vault()["privfill_vault"], 2)

    def test_restoring_the_old_vault_says_it_is_in_format_1(self):
        self.migrate()
        store = self.store()
        store.restore(FIXTURE_VERSION)
        self.assertIn("format 1", store.notice)
        self.assert_no_value(store.notice)

    def test_a_backup_of_another_vault_with_the_same_version_does_not_hide_the_pinned_one(self):
        """A vault made anew in the same place counts its versions from 1 again."""
        self.migrate()
        other = os.path.join(self.dir, "other", "vault.json")
        write_format1(other, [("name", "text", "Someone Else")], PassphraseUnlock(lambda kind: "x", cost=2 ** 10))
        shutil.copyfile(other, os.path.join(self.dir, "store", BACKUP_DIR, f"vault-{FIXTURE_VERSION}.json"))
        store = self.store()
        self.assertEqual(store.pinned(), {FIXTURE_VERSION})
        store.restore(FIXTURE_VERSION)
        self.assertEqual(self.store(history=False).read("name"), VALUES["name"])

    def test_the_migrated_vault_can_be_restored_after_going_back(self):
        _, store = self.migrate()
        migrated = self.vault()["version"]
        self.store().restore(FIXTURE_VERSION)
        self.assertIn(migrated, [v for v, _, _ in self.store().backups()])
        self.store().restore(migrated)
        self.assertEqual(self.vault()["privfill_vault"], 2)
        self.assertEqual(self.store().read("phone"), VALUES["phone"])


class TestTheOldFileIsKeptBeforeItIsReplaced(Case):
    """The migration replaces the format 1 file only once its copy is on disk and holds the same bytes.
    Each failure of the backup step must stop the migration with the old file untouched."""

    def pinned_path(self):
        return os.path.join(self.dir, "store", BACKUP_DIR, f"vault-{FIXTURE_VERSION}-format1.json")

    def assert_not_migrated(self, original, injected):
        store = self.store()
        with injected:
            with self.assertRaises(Damaged) as caught:
                store.read("name")
        self.assertEqual(str(caught.exception), NOT_MIGRATED)
        self.assertEqual(self.bytes(), original)
        self.assertEqual(self.vault()["privfill_vault"], 1)
        self.assertIsNone(store.notice, "no note may claim that the old file was kept")
        self.assertEqual(glob.glob(os.path.join(self.dir, "store", BACKUP_DIR, "*")), [])
        self.assertEqual(glob.glob(os.path.join(self.dir, "store", ".*tmp*")), [])
        # Once the fault is gone, the next unlock migrates and keeps the backup.
        self.assertEqual(self.store().read("name"), VALUES["name"])
        with open(self.pinned_path(), "rb") as f:
            self.assertEqual(f.read(), original)

    def test_failing_to_read_the_old_file_again_for_the_backup_stops_the_migration(self):
        original = self.copy_fixture()

        def unreadable(src, dst, *args, **kw):
            raise PermissionError("injected: the old file cannot be read again")

        self.assert_not_migrated(original, mock.patch.object(vault_module.shutil, "copyfile", unreadable))

    def test_a_short_copy_stops_the_migration(self):
        original = self.copy_fixture()
        real = shutil.copyfile

        def short(src, dst, *args, **kw):
            real(src, dst)
            with open(dst, "r+b") as f:
                f.truncate(os.path.getsize(dst) // 2)

        self.assert_not_migrated(original, mock.patch.object(vault_module.shutil, "copyfile", short))

    def test_failing_to_write_the_backup_stops_the_migration(self):
        original = self.copy_fixture()
        real = vault_module.atomic_write

        def full(path, writer, **kw):
            if path == self.pinned_path():
                raise OSError(28, "injected: no space left on device")
            real(path, writer, **kw)

        self.assert_not_migrated(original, mock.patch.object(vault_module, "atomic_write", full))

    def test_failing_to_read_the_backup_back_stops_the_migration(self):
        original = self.copy_fixture()
        real = VaultStore._bytes

        def bytes_of(path):
            if path == self.pinned_path():
                raise OSError(5, "injected: input/output error")
            return real(path)

        self.assert_not_migrated(original, mock.patch.object(VaultStore, "_bytes", staticmethod(bytes_of)))

    def test_failing_to_read_the_old_file_before_the_backup_stops_the_migration(self):
        original = self.copy_fixture()
        real = VaultStore._bytes
        calls = []

        def bytes_of(path):
            calls.append(path)
            if path == self.path and calls.count(self.path) == 3:  # unlock, the re-read under the lock, then this
                raise OSError(5, "injected: input/output error")
            return real(path)

        self.assert_not_migrated(original, mock.patch.object(VaultStore, "_bytes", staticmethod(bytes_of)))

    def test_a_backup_directory_that_cannot_be_made_stops_the_migration(self):
        original = self.copy_fixture()
        with open(os.path.join(self.dir, "store", BACKUP_DIR), "w") as f:
            f.write("not a directory")
        with self.assertRaises(Damaged) as caught:
            self.store().read("name")
        self.assertEqual(str(caught.exception), NOT_MIGRATED)
        self.assertEqual(self.bytes(), original)

    def test_a_different_pinned_backup_of_that_version_is_never_overwritten(self):
        original = self.copy_fixture()
        os.makedirs(os.path.join(self.dir, "store", BACKUP_DIR))
        write_format1(self.pinned_path(), [("name", "text", "Someone Else")], PassphraseUnlock(lambda k: "x", cost=2 ** 10))
        with open(self.pinned_path(), "rb") as f:
            other = f.read()
        with self.assertRaises(Damaged) as caught:
            self.store().read("name")
        self.assertIn("never overwritten", str(caught.exception))
        self.assertEqual(self.bytes(), original)
        with open(self.pinned_path(), "rb") as f:
            self.assertEqual(f.read(), other)

    def test_an_identical_pinned_backup_from_an_earlier_attempt_is_kept(self):
        original = self.copy_fixture()
        os.makedirs(os.path.join(self.dir, "store", BACKUP_DIR))
        with open(self.pinned_path(), "wb") as f:
            f.write(original)
        self.assertEqual(self.store().read("name"), VALUES["name"])
        self.assertEqual(self.vault()["privfill_vault"], 2)


class Fault:
    """One I/O step of the backup stage that fails with an errno, while the patch is active.

    Steps are told apart by what they act on (the backups directory, the vault's directory, a file
    in the backups directory, the pinned backup), never by call counts, so the test does not
    depend on how many other reads and writes happen around them.
    """

    def __init__(self, case, step, code=errno.EIO):
        self.case, self.step, self.code = case, step, code
        self.hit = []
        self.patches = []

    def fail(self):
        self.hit.append(self.step)
        raise OSError(self.code, f"injected at {self.step}")

    def same(self, fd_or_path, path):
        try:
            a = os.fstat(fd_or_path) if isinstance(fd_or_path, int) else os.stat(fd_or_path)
            b = os.stat(path)
        except OSError:
            return False
        return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)

    def in_backups(self, fd):
        """Whether fd is a regular file in the backups directory (the temporary copy, or the pinned one)."""
        backups = self.case.backups()
        if not stat.S_ISREG(os.fstat(fd).st_mode) or not os.path.isdir(backups):
            return False
        return any(self.same(fd, os.path.join(backups, n)) for n in os.listdir(backups))

    def __enter__(self):
        case, step = self.case, self.step
        real_fsync, real_open, real_replace = os.fsync, os.open, os.replace
        real_copy, real_makedirs, real_chmod = shutil.copyfile, os.makedirs, os.chmod

        def fsync(fd):
            if step == "fsync the backup file" and self.in_backups(fd):
                self.fail()
            if step == "fsync the backups directory" and self.same(fd, case.backups()):
                self.fail()
            if step == "fsync the vault's directory" and self.same(fd, case.store_dir()):
                self.fail()
            if step == "fsync every directory" and stat.S_ISDIR(os.fstat(fd).st_mode):
                self.fail()
            return real_fsync(fd)

        def open_(path, flags, *args, **kw):
            if step == "open the backups directory to sync it" and os.path.isdir(path) \
                    and self.same(path, case.backups()):
                self.fail()
            return real_open(path, flags, *args, **kw)

        def replace(src, dst, *args, **kw):
            if step == "rename the backup into place" and dst == case.pinned_path():
                self.fail()
            return real_replace(src, dst, *args, **kw)

        def copyfile(src, dst, *args, **kw):
            if step == "write the backup":
                self.fail()
            return real_copy(src, dst, *args, **kw)

        def makedirs(path, *args, **kw):
            if step == "make the backups directory" and os.path.abspath(path) == case.backups():
                self.fail()
            return real_makedirs(path, *args, **kw)

        def chmod(path, mode, *args, **kw):
            if step == "set the backup's mode" and path == case.pinned_path():
                self.fail()
            return real_chmod(path, mode, *args, **kw)

        real_bytes = VaultStore._bytes

        def bytes_of(path):
            if step == "read the backup back" and path == case.pinned_path():
                self.fail()
            return real_bytes(path)

        self.patches = [mock.patch("os.fsync", fsync), mock.patch("os.open", open_), mock.patch("os.replace", replace),
                        mock.patch.object(vault_module.shutil, "copyfile", copyfile),
                        mock.patch("os.makedirs", makedirs), mock.patch("os.chmod", chmod),
                        mock.patch.object(VaultStore, "_bytes", staticmethod(bytes_of))]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


class TestEveryBackupStepMustSucceed(Case):
    """Parameterised fault injection over the backup stage of the migration, on a synthetic vault.
    Each I/O step fails in turn; every time the migration stops, the old file keeps its bytes, the
    vault is not in format 2 and nothing says a backup was kept. A step the platform reports as not
    supported (syncing a directory on some file systems) is the one failure that is tolerated."""

    NEW = ["make the backups directory", "fsync the vault's directory", "write the backup", "fsync the backup file",
           "rename the backup into place", "fsync the backups directory", "open the backups directory to sync it",
           "set the backup's mode", "read the backup back"]
    REUSED = ["fsync the vault's directory", "fsync the backup file", "fsync the backups directory",
              "open the backups directory to sync it"]

    def setUp(self):
        super().setUp()
        write_format1(self.path, ITEMS, PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10), version=3)
        self.original = self.bytes()

    def backups(self):
        return os.path.join(self.dir, "store", BACKUP_DIR)

    def store_dir(self):
        return os.path.join(self.dir, "store")

    def pinned_path(self):
        return os.path.join(self.backups(), "vault-3-format1.json")

    def keep_an_identical_backup(self):
        os.makedirs(self.backups(), mode=0o700)
        with open(self.pinned_path(), "wb") as f:
            f.write(self.original)

    def assert_stopped(self, step, reused=False):
        store = self.store()
        with Fault(self, step) as fault:
            with self.assertRaises(Damaged, msg=step) as caught:
                store.read("name")
        self.assertTrue(fault.hit, f"the fault at {step!r} was never reached")
        self.assertEqual(str(caught.exception), NOT_MIGRATED, step)
        self.assertEqual(self.bytes(), self.original, step)
        self.assertEqual(self.vault()["privfill_vault"], 1, step)
        self.assertIsNone(store.notice, step)
        left = sorted(os.listdir(self.backups())) if os.path.isdir(self.backups()) else []
        self.assertEqual(left, ["vault-3-format1.json"] if reused else [], step)  # no copy, no temporary file
        if reused:
            with open(self.pinned_path(), "rb") as f:
                self.assertEqual(f.read(), self.original, step)
        # With the fault gone the next unlock migrates.
        again = self.store()
        self.assertEqual(again.read("name"), VALUES["name"], step)
        self.assertIn("upgraded to format 2", again.notice)
        with open(self.pinned_path(), "rb") as f:
            self.assertEqual(f.read(), self.original, step)

    def test_each_step_of_a_new_backup_failing_stops_the_migration(self):
        for step in self.NEW:
            with self.subTest(step=step):
                self.setUp_again()
                self.assert_stopped(step)

    def test_each_step_of_reusing_an_identical_backup_failing_stops_the_migration(self):
        for step in self.REUSED:
            with self.subTest(step=step):
                self.setUp_again()
                self.keep_an_identical_backup()
                self.assert_stopped(step, reused=True)

    def setUp_again(self):
        shutil.rmtree(os.path.join(self.dir, "store"), ignore_errors=True)
        write_format1(self.path, ITEMS, PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10), version=3)
        self.original = self.bytes()

    def test_a_platform_that_cannot_sync_a_directory_still_migrates(self):
        for code in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
            for reused in (False, True):
                with self.subTest(errno=errno.errorcode[code], reused=reused):
                    self.setUp_again()
                    if reused:
                        self.keep_an_identical_backup()
                    store = self.store()
                    with Fault(self, "fsync every directory", code) as fault:
                        self.assertEqual(store.read("name"), VALUES["name"])
                    self.assertTrue(fault.hit)
                    self.assertEqual(self.vault()["privfill_vault"], 2)
                    self.assertIn("upgraded to format 2", store.notice)
                    with open(self.pinned_path(), "rb") as f:
                        self.assertEqual(f.read(), self.original)

    def test_other_writes_still_tolerate_a_failed_directory_sync(self):
        """Only the migration's backup is held to the strict rule; every other write behaves as before."""
        self.store().read("name")  # migrated, without faults
        store = self.store()
        with Fault(self, "fsync every directory") as fault:
            self.assertFalse(store.write("city", "Example Town"))
            target = os.path.join(self.dir, "plain.txt")

            def w(tmp):
                with open(tmp, "w") as f:
                    f.write("x")

            atomic_module.atomic_write(target, w)
        self.assertTrue(fault.hit)
        self.assertEqual(self.store().read("city"), "Example Town")

    def test_the_strict_directory_sync_raises_everything_but_unsupported(self):
        with Fault(self, "fsync every directory", errno.EIO):
            with self.assertRaises(OSError):
                atomic_module.fsync_dir(self.dir)
            atomic_module.fsync_dir_if_possible(self.dir)
        with Fault(self, "fsync every directory", errno.EINVAL):
            atomic_module.fsync_dir(self.dir)


class TestBackupsThatShareAVersion(Case):
    """A vault made anew in the same place counts its versions from 1 again, so a rotated backup and
    the pinned one from before the upgrade can carry the same number. Neither may hide the other, and
    when it cannot be told which belongs to the current vault, the person names one."""

    OTHER = [("name", "text", "Someone Else"), ("phone", "phone", "13700137000")]

    def setUp(self):
        super().setUp()
        self.copy_fixture()
        self.store().read("name")  # migrate: the pinned backup is version FIXTURE_VERSION
        other = os.path.join(self.dir, "other", "vault.json")
        write_format1(other, self.OTHER, PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10),
                      version=FIXTURE_VERSION)
        shutil.copyfile(other, os.path.join(self.dir, "store", BACKUP_DIR, f"vault-{FIXTURE_VERSION}.json"))

    def lose_current(self):
        os.unlink(self.path)

    def labels(self):
        return [(b["label"], b["before_format_2"]) for b in self.store().kept()]

    def test_both_are_listed_under_labels_of_their_own(self):
        self.lose_current()
        listed = self.labels()
        self.assertIn((f"{FIXTURE_VERSION}-format1", True), listed)
        self.assertIn((f"{FIXTURE_VERSION}-regular", False), listed)
        self.assertEqual(self.store().pinned(), {FIXTURE_VERSION})

    def test_a_bare_version_is_refused_when_the_current_vault_is_missing(self):
        self.lose_current()
        with self.assertRaises(StoreError) as caught:
            self.store().restore(FIXTURE_VERSION)
        message = str(caught.exception)
        self.assertIn(f"restore {FIXTURE_VERSION}-format1", message)
        self.assertIn(f"restore {FIXTURE_VERSION}-regular", message)
        self.assert_no_value(message)
        self.assertFalse(os.path.exists(self.path), "nothing may be restored before the person chooses")

    def test_a_bare_version_is_refused_when_the_current_vault_is_damaged(self):
        with open(self.path, "w", encoding="utf8") as f:
            f.write("{ damaged")
        with self.assertRaises(StoreError):
            self.store().restore(FIXTURE_VERSION)
        self.assertEqual(self.raw(), "{ damaged")

    def test_the_backup_from_before_the_upgrade_can_be_named(self):
        self.lose_current()
        self.assertEqual(self.store().restore(f"{FIXTURE_VERSION}-format1"), len(ITEMS))
        reader = self.store(history=False)
        self.assertEqual([reader.read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])

    def test_the_other_backup_can_be_named(self):
        self.lose_current()
        self.assertEqual(self.store().restore(f"{FIXTURE_VERSION}-regular"), len(self.OTHER))
        self.assertEqual(self.store(history=False).read("name"), "Someone Else")

    def test_the_one_that_belongs_to_the_current_vault_is_meant_by_a_bare_version(self):
        self.store().restore(FIXTURE_VERSION)
        self.assertEqual(self.store(history=False).read("name"), VALUES["name"])

    def test_two_backups_of_the_current_vault_with_one_version_need_a_name(self):
        pinned = os.path.join(self.dir, "store", BACKUP_DIR, f"vault-{FIXTURE_VERSION}-format1.json")
        shutil.copyfile(pinned, os.path.join(self.dir, "store", BACKUP_DIR, f"vault-{FIXTURE_VERSION}.json"))
        before = self.bytes()
        with self.assertRaises(StoreError):
            self.store().restore(FIXTURE_VERSION)
        self.assertEqual(self.bytes(), before)

    def test_a_label_for_a_backup_that_is_not_there_is_refused(self):
        for label in (f"{FIXTURE_VERSION + 1}-format1", "1-regular", "x", f"{FIXTURE_VERSION}-format2", ""):
            with self.assertRaises(StoreError, msg=label):
                self.store().restore(label)


# A child process that opens the vault as the program does, waits for the others, then does one thing.
CHILD = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, {root!r})
    from privfill.vault import PassphraseUnlock, VaultStore
    real = VaultStore._upgraded
    def slow(self, vault):  # widen the window in which two migrations could overlap
        time.sleep(0.3)
        return real(self, vault)
    VaultStore._upgraded = slow
    store = VaultStore({path!r}, PassphraseUnlock(lambda kind: {passphrase!r}, cost=2 ** 10), history=True)
    store.names()
    while not os.path.exists({go!r}):
        time.sleep(0.005)
    if sys.argv[1] == "read":
        assert store.read("phone") == {phone!r}
    else:
        store.write(sys.argv[1], sys.argv[2])
    print("migrated here" if store.notice else "used another's migration")
""")


class TestConcurrentFirstUnlock(Case):
    def run_children(self, jobs):
        go = os.path.join(self.dir, "go")
        code = CHILD.format(root=ROOT, path=self.path, passphrase=PASSPHRASE, go=go, phone=VALUES["phone"])
        env = dict(os.environ, HOME=self.home)
        children = [subprocess.Popen([sys.executable, "-c", code, *job], env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for job in jobs]
        open(go, "w").close()
        results = [c.communicate(timeout=120) for c in children]
        for c, (out, err) in zip(children, results):
            self.assertEqual(c.returncode, 0, err)
            self.assert_no_value(out + err)
        return [out.strip() for out, _ in results]

    def test_readers_unlocking_an_old_vault_at_once_migrate_it_once(self):
        self.copy_fixture()
        said = self.run_children([("read",)] * 6)
        self.assertEqual(said.count("migrated here"), 1, said)
        vault = self.vault()
        self.assertEqual((vault["privfill_vault"], vault["version"]), (2, FIXTURE_VERSION + 1))
        self.assertEqual(self.store().pinned(), {FIXTURE_VERSION})
        self.assertEqual([self.store().read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])

    def test_writers_unlocking_an_old_vault_at_once_lose_nothing(self):
        self.copy_fixture()
        jobs = [(f"new {i}", f"Value Number {i}") for i in range(6)]
        said = self.run_children(jobs + [("read",)] * 2)
        self.assertEqual(said.count("migrated here"), 1, said)
        store = self.store()
        self.assertEqual([store.read(n) for n, _, _ in ITEMS], [v for _, _, v in ITEMS])
        self.assertEqual([store.read(n) for n, _ in jobs], [v for _, v in jobs])
        vault = self.vault()
        self.assertEqual((vault["privfill_vault"], vault["version"]), (2, FIXTURE_VERSION + 1 + len(jobs)))
        self.assertEqual(len(glob.glob(os.path.join(self.dir, "store", BACKUP_DIR, "*-format1.json"))), 1)
        self.assertEqual(glob.glob(os.path.join(self.dir, "store", "*.tmp*")), [])


class TamperCase(Case):
    """A format 2 vault with items whose coordinates, order and preferred marks differ."""

    def setUp(self):
        super().setUp()
        store = self.store()
        store.write("email", "jane@example.com", "email")
        store.write("phone", "13800138000", "phone")
        # Coordinates, order and preferred marks are not yet set by any command (later issues do
        # that); here they are set the way the vault itself would, by the holder of the key.
        self.reseal(lambda vault, s: self.decorate(vault, s))

    @staticmethod
    def item(vault, name):
        return next(i for i in vault["items"] if i["attribute"] == name)

    def decorate(self, vault, store):
        vault["dimensions"].append({"name": "场景", "kind": "custom", "hidden": False})
        for name, coords, order, preferred in (("email", {"场景": "学校"}, 2, True), ("phone", {"场景": "工作"}, 1, False)):
            entry = self.item(vault, name)
            value, hidden = store._value(vault, entry), store._hidden(vault, entry)
            entry.update(coords=coords, order=order, preferred=preferred)
            store._encrypt_item(vault, store._data_key, entry, value, hidden)

    def reseal(self, change):
        """Change the vault and seal it again with the real key, as only the key's holder could: what
        is then left to catch the change is each item's associated data."""
        store = self.store()
        vault = store._opened()
        change(vault, store)
        vault["seal"] = store._seal(vault, store._data_key)
        with open(self.path, "w", encoding="utf8") as f:
            json.dump(vault, f)

    def edit(self, change):
        """Change the vault file as someone without the key can."""
        vault = self.vault()
        change(vault)
        with open(self.path, "w", encoding="utf8") as f:
            json.dump(vault, f)

    def assert_damaged(self, *names):
        for name in names:
            with self.assertRaises(Damaged, msg=name) as caught:
                self.store().read(name)
            self.assert_no_value(str(caught.exception))
            self.assertNotIn("学校", str(caught.exception))


class TestTampering(TamperCase):
    def test_the_decorated_vault_reads_back(self):
        store = self.store()
        self.assertEqual((store.read("email"), store.read("phone")), ("jane@example.com", "13800138000"))
        vault = self.vault()
        self.assertEqual(self.item(vault, "email")["coords"], {"场景": "学校"})

    def moved(self, field):
        def swap(vault, store):
            a, b = self.item(vault, "email"), self.item(vault, "phone")
            a[field], b[field] = b[field], a[field]
        return swap

    def test_moving_coordinates_between_items_is_detected_even_when_resealed(self):
        self.reseal(self.moved("coords"))
        self.assert_damaged("email", "phone")

    def test_moving_the_order_between_items_is_detected_even_when_resealed(self):
        self.reseal(self.moved("order"))
        self.assert_damaged("email", "phone")

    def test_moving_the_preferred_mark_between_items_is_detected_even_when_resealed(self):
        self.reseal(self.moved("preferred"))
        self.assert_damaged("email", "phone")

    def test_moving_hidden_coordinates_between_items_is_detected_even_when_resealed(self):
        self.reseal(self.moved("hidden"))
        self.assert_damaged("email", "phone")

    def test_moving_item_identities_is_detected_even_when_resealed(self):
        self.reseal(self.moved("id"))
        self.assert_damaged("email", "phone")

    def test_changing_a_coordinate_is_detected_even_when_resealed(self):
        self.reseal(lambda v, s: self.item(v, "email")["coords"].update({"场景": "工作"}))
        self.assert_damaged("email")

    def test_any_change_without_the_key_breaks_the_seal(self):
        changes = [
            lambda v: self.item(v, "email").update(preferred=False),
            lambda v: self.item(v, "email").update(order=1),
            lambda v: self.item(v, "email")["coords"].update({"场景": "工作"}),
            lambda v: v["dimensions"][0].update(hidden=False),
            lambda v: v["dimensions"].append({"name": "项目", "kind": "custom", "hidden": False}),
            lambda v: v["subjects"].append(dict(v["subjects"][0], id="s2")),
            lambda v: v["subjects"][0].update(aliases=v["subjects"][0]["aliases"][::-1]),
            lambda v: self.item(v, "phone").update(sensitivity="low"),
            lambda v: v["items"].reverse(),
        ]
        good = self.raw()
        for i, change in enumerate(changes):
            with open(self.path, "w", encoding="utf8") as f:
                f.write(good)
            self.edit(change)
            with self.assertRaises(Damaged, msg=i) as caught:
                self.store().read("phone")
            self.assertIn("seal", str(caught.exception), i)

    def test_a_hidden_coordinate_in_the_clear_is_not_a_vault(self):
        self.edit(lambda v: self.item(v, "phone")["coords"].update({SUBJECT: SELF}))
        with self.assertRaises(Damaged) as caught:
            self.store().names()
        self.assertIn("not in the vault format", str(caught.exception))

    def test_altered_subject_aliases_are_detected(self):
        self.reseal(lambda v, s: v["subjects"][0].update(aliases=s._subject(v, s._data_key, "s2", ["x"])["aliases"]))
        with self.assertRaises(Damaged):
            self.store().aliases(SELF)


class TestFormat2(Case):
    def test_a_new_vault_is_written_in_format_2_with_its_aliases_encrypted(self):
        store = self.store()
        store.write("name", "Jane Roe")
        vault = self.vault()
        self.assertEqual(vault["privfill_vault"], 2)
        self.assertEqual(store.dimensions(), [(SUBJECT, "subject", True)])
        self.assertEqual(self.store().aliases(SELF), ["本人", "self"])
        self.assertNotIn("本人", self.raw())  # aliases never stand in the file in the clear
        self.assertNotIn("Jane Roe", self.raw())
        self.assertEqual(glob.glob(os.path.join(self.dir, "store", BACKUP_DIR, "*-format1.json")), [])

    def test_several_items_of_one_attribute_need_a_preferred_one(self):
        store = self.store()
        store.write("email", "jane@example.com", "email")
        vault = store._opened()
        first = next(i for i in vault["items"] if i["attribute"] == "email")
        second = {"id": "0123456789abcdef", "attribute": "email", "type": "email", "updated": first["updated"],
                  "coords": {}, "order": 2, "preferred": False}
        store._encrypt_item(vault, store._data_key, second, "roe@example.org", {SUBJECT: SELF})
        vault["items"].append(second)
        vault["seal"] = store._seal(vault, store._data_key)
        with open(self.path, "w", encoding="utf8") as f:
            json.dump(vault, f)
        with self.assertRaises(Ambiguous) as caught:
            self.store().read("email")
        self.assertEqual(caught.exception.code, 2)
        self.assertNotIn("example", str(caught.exception))
        self.assertEqual(self.store().names(), ["email"])  # an attribute is listed once

        store = self.store()
        vault = store._opened()
        entry = next(i for i in vault["items"] if i["id"] == second["id"])
        entry["preferred"] = True
        store._encrypt_item(vault, store._data_key, entry, "roe@example.org", {SUBJECT: SELF})
        vault["seal"] = store._seal(vault, store._data_key)
        with open(self.path, "w", encoding="utf8") as f:
            json.dump(vault, f)
        self.assertEqual(self.store().read("email"), "roe@example.org")

    def test_an_item_of_another_subject_is_not_the_persons_own(self):
        store = self.store()
        store.create()
        vault = store._opened()
        vault["subjects"].append(store._subject(vault, store._data_key, "s1", ["妻子"]))
        entry = {"id": "fedcba9876543210", "attribute": "name", "type": "text", "updated": "2026-01-02T03:04:05Z",
                 "coords": {}, "order": 1, "preferred": False}
        store._encrypt_item(vault, store._data_key, entry, "Joan Roe", {SUBJECT: "s1"})
        vault["items"].append(entry)
        store._save(vault)
        self.assertIsNone(self.store().read("name"))
        self.store().write("name", "Jane Roe")
        self.assertEqual(self.store().read("name"), "Jane Roe")
        self.assertEqual(len(self.vault()["items"]), 2)
        self.assertEqual(self.store().aliases("s1"), ["妻子"])
        self.assertNotIn("妻子", self.raw())

    def test_the_hidden_coordinates_are_encrypted_apart_from_the_value(self):
        """Matching an item decrypts its coordinates, never its value."""
        store = self.store()
        store.write("phone", "13800138000", "phone")
        store.write("name", "Jane Roe")
        vault = store._opened()
        self.item_of(vault, "name")["ciphertext"] = self.item_of(vault, "name")["ciphertext"][::-1]
        vault["seal"] = store._seal(vault, store._data_key)
        with open(self.path, "w", encoding="utf8") as f:
            json.dump(vault, f)
        self.assertEqual(self.store().read("phone"), "13800138000")

    @staticmethod
    def item_of(vault, name):
        return next(i for i in vault["items"] if i["attribute"] == name)

    def test_the_canonical_text_does_not_depend_on_key_order(self):
        self.assertEqual(canonical({"b": 1, "a": [2, {"d": 3, "c": 4}]}), canonical({"a": [2, {"c": 4, "d": 3}], "b": 1}))


class TestCommandsOnAnOldVault(Case):
    """The real program on a copy of the format 1 fixture, with a fake HOME and test hooks."""

    MASTER = ("{{name}} | {{地址}} | {{birthday}} | {{birthday|年月日}} | {{birthday|YYYY/MM/DD}} | "
              "{{phone}} | {{phone|last4}} | {{id number|后4位}} | {{email}} | {{height}} | {{size}}")
    EXPECTED = ("Jane Roe | 示例路 1 号 ｜ Ünit 2 🏠 | 2005-03-04 | 2005年3月4日 | 2005/03/04 | "
                "13800138000 | 8000 | 002X | jane@example.com | 175 | M")

    def setUp(self):
        super().setUp()
        self.copy_fixture()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PRIVFILL_")}
        self.env.update(HOME=self.home, PRIVFILL_VAULT=self.path, PRIVFILL_LANG="en",
                        PRIVFILL_PASSPHRASE_TEST=PASSPHRASE, PRIVFILL_CONFIRM_TEST="yes",
                        QT_QPA_PLATFORM="offscreen")
        self.outputs = []

    def tearDown(self):
        for out in self.outputs:
            self.assert_no_value(out)
        self.assertEqual(os.listdir(self.home), [], "nothing may be written to the home directory")
        super().tearDown()

    def tool(self, *args, **env):
        p = subprocess.run([sys.executable, TOOL, *args], env=dict(self.env, **env), cwd=self.dir,
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
        self.outputs.append(p.stdout + p.stderr)
        return p.returncode, p.stdout + p.stderr

    def file(self, name, text=None):
        path = os.path.join(self.dir, name)
        if text is not None:
            with open(path, "w", encoding="utf8") as f:
                f.write(text)
        return path

    def rendered(self, name):
        with open(self.file(name), encoding="utf8") as f:
            return f.read()

    def test_every_placeholder_fills_the_same_before_and_after_migration(self):
        master = self.file("m.md", self.MASTER)
        # Before: the format 1 file read as it is, by a store that does not migrate.
        from privfill.cli import main
        with mock.patch("sys.stdout"), mock.patch.dict(os.environ, self.env):
            code = main(["privfill", "render", master, self.file("before.md")], store=self.store(history=False))
        self.assertEqual(code, 0)
        self.assertEqual(self.vault()["privfill_vault"], 1)
        # After: the real program, which migrates on its first unlock.
        rc, out = self.tool("render", master, self.file("after.md"))
        self.assertEqual(rc, 0, out)
        self.assertIn("Note: the vault was upgraded to format 2", out)
        self.assertEqual(self.vault()["privfill_vault"], 2)
        self.assertEqual(self.rendered("before.md"), self.EXPECTED)
        self.assertEqual(self.rendered("after.md"), self.EXPECTED)
        rc, out = self.tool("render", master, self.file("again.md"))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("upgraded", out)
        self.assertEqual(self.rendered("again.md"), self.EXPECTED)

    def test_the_keyring_entry_still_opens_the_vault_through_the_program(self):
        master = self.file("m.md", "{{phone|last4}}")
        rc, out = self.tool("render", master, self.file("o.md"), PRIVFILL_KEYRING_TEST=self.keyring,
                            PRIVFILL_PASSPHRASE_TEST="not the passphrase")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rendered("o.md"), "8000")

    def test_keys_and_unlock_status_work_on_an_old_vault_without_migrating(self):
        rc, out = self.tool("--json", "keys")
        self.assertEqual((rc, json.loads(out)["items"]), (0, [n for n, _, _ in ITEMS]))
        self.assertEqual(self.vault()["privfill_vault"], 1)

    def test_restore_lists_and_puts_back_the_vault_from_before_the_upgrade(self):
        rc, out = self.tool("fill", self.file("m.md", "{{name}}"))
        self.assertEqual(rc, 0, out)
        rc, out = self.tool("--json", "restore")
        self.assertEqual(rc, 0, out)
        doc = json.loads(out)
        pinned = [b for b in doc["backups"] if b["before_format_2"]]
        self.assertEqual([(b["version"], b["items"]) for b in pinned], [(FIXTURE_VERSION, len(ITEMS))])
        self.assertIn("before the upgrade to format 2", doc["message"])
        rc, out = self.tool("restore", str(FIXTURE_VERSION))
        self.assertEqual(rc, 0, out)
        self.assertIn("format 1", out)
        self.assertEqual(self.vault()["privfill_vault"], 1)
        rc, out = self.tool("render", self.file("m2.md", self.MASTER), self.file("o.md"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rendered("o.md"), self.EXPECTED)

    def test_restore_asks_which_backup_when_two_share_a_version_and_the_vault_is_gone(self):
        rc, out = self.tool("fill", self.file("m.md", "{{name}}"))
        self.assertEqual(rc, 0, out)
        other = os.path.join(self.dir, "other", "vault.json")
        write_format1(other, [("name", "text", "Someone Else")], PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10))
        shutil.copyfile(other, os.path.join(self.dir, "store", BACKUP_DIR, f"vault-{FIXTURE_VERSION}.json"))
        os.unlink(self.path)
        rc, out = self.tool("--json", "restore")
        labels = {b["label"]: b["before_format_2"] for b in json.loads(out)["backups"]}
        self.assertEqual(labels, {f"{FIXTURE_VERSION}-format1": True, f"{FIXTURE_VERSION}-regular": False})
        rc, out = self.tool("restore", str(FIXTURE_VERSION))
        self.assertEqual(rc, 1, out)
        self.assertIn(f"restore {FIXTURE_VERSION}-format1", out)
        self.assertFalse(os.path.exists(self.path))
        rc, out = self.tool("restore", f"{FIXTURE_VERSION}-format1")
        self.assertEqual(rc, 0, out)
        rc, out = self.tool("render", self.file("m2.md", self.MASTER), self.file("o.md"))
        self.assertEqual((rc, self.rendered("o.md")), (0, self.EXPECTED), out)

    def test_a_backup_that_cannot_be_kept_stops_the_command_and_leaves_the_old_vault(self):
        with open(os.path.join(self.dir, "store", BACKUP_DIR), "w") as f:
            f.write("not a directory")
        before = self.bytes()
        rc, out = self.tool("render", self.file("m.md", "{{name}}"), self.file("o.md"))
        self.assertEqual(rc, 1, out)
        self.assertIn("was not upgraded to format 2", out)
        self.assertNotIn("Note:", out)
        self.assertEqual(self.bytes(), before)
        self.assertFalse(os.path.exists(self.file("o.md")))

    def test_the_upgrade_is_reported_even_when_the_command_then_fails(self):
        """Removing the only unlock method is refused after the unlock has already migrated the vault."""
        os.unlink(self.path)
        write_format1(self.path, ITEMS, PassphraseUnlock(lambda kind: PASSPHRASE, cost=2 ** 10))
        rc, out = self.tool("unlock", "remove", "passphrase")
        self.assertEqual(rc, 1, out)
        self.assertIn("only way to unlock", out)
        self.assertIn("Note: the vault was upgraded to format 2", out)
        self.assertIn("restore 3-format1", out)
        self.assertEqual(self.vault()["privfill_vault"], 2)
        rc, out = self.tool("unlock", "remove", "passphrase")
        self.assertNotIn("upgraded", out)

    def test_a_form_entry_on_an_old_vault_migrates_and_stores(self):
        spec = json.dumps({"fields": [{"name": "nickname"}]})
        rc, out = self.tool("form", spec, PRIVFILL_FORM_TEST=json.dumps({"nickname": "JR-Nickname"}))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("JR-Nickname", out)
        rc, out = self.tool("render", self.file("m.md", "{{nickname}} {{name}}"), self.file("o.md"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rendered("o.md"), "JR-Nickname Jane Roe")


if __name__ == "__main__":
    unittest.main()
