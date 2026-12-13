"""The encrypted vault: a Store whose values are encrypted one item at a time.

The vault is one JSON file (mode 600, directory 700); docs/vault.md describes it in full:

    {"privfill_vault": 2,
     "id": "<random vault identity>",
     "unlock": [{"method": "passphrase", ...}],     how the data key is wrapped
     "dimensions": [{"name", "kind", "hidden"}],
     "subjects": [{"id", "nonce", "aliases"}],       aliases encrypted
     "items": [{"id", "attribute", "type", "updated", "coords", "order", "preferred",
                "hidden": {"nonce", "ciphertext"}, "nonce", "ciphertext"}, ...],
     "seal": {...}}

A random 256-bit data key encrypts every value with AES-256-GCM under a fresh nonce. The associated
data of an item is the vault identity, the item's identity, attribute, type, update time, visible
coordinates, order and preferred mark, so none of them can be changed, and no ciphertext can be
moved to another item or another vault, without the decryption failing. Hidden coordinates are
encrypted apart from the value under the same associated data, so matching never decrypts a value.
The data key itself is stored wrapped by an unlock key, which an Unlock method produces; changing
the method rewraps the data key and leaves the items alone.

Attributes, types, update times and visible coordinates are readable without unlocking. They are
checked when the item is decrypted, and the seal over the whole file is checked on every unlock.

A vault in format 1 (items with a name instead of an attribute, no coordinates) is migrated on the
first unlock of the person's own vault: each item keeps its name as its attribute and gets the
subject self, and the format 1 file is kept as a backup that is never rotated away.
"""
import base64
import contextlib
import fcntl
import json
import os
import re
import shutil
import time

from .atomic import atomic_write, fsync_dir, fsync_dir_if_possible, temp_prefix
from .store import Cancelled, Damaged, Locked, MissingLibrary, Store, StoreError

FORMAT = 2  # the format new and migrated vaults are written in
OLD_FORMAT = 1  # read, and migrated on first unlock
KEY_BYTES = 32
NONCE_BYTES = 12
COST = 2 ** 17  # scrypt N with r=8: 128 MiB of memory per passphrase guess
TEST_COST = 2 ** 10  # for vaults whose passphrase comes from a test hook
MAX_COST = 2 ** 20  # a vault file may not ask for more than 1 GiB
ATTEMPTS = 3  # passphrase tries per run
NOT_A_VAULT = "the vault file is not in the vault format"
NOT_MIGRATED = ("the vault was not upgraded to format 2: its old file could not be kept as a backup; "
                "nothing was changed")
STATE_FILE = "vault.state.json"  # the newest version of each vault saved here, for rollback detection
BACKUP_DIR = "backups"
BACKUP_NAME = re.compile(r"vault-(\d+)(-format1)?\.json")
BACKUP_LABEL = re.compile(r"(\d+)(-format1|-regular)?")  # how restore names one backup
KEEP_BACKUPS = 5
PINNED = "-format1"  # suffix of the backup kept before a migration; it is never rotated away
REGULAR = "-regular"  # names a rotated backup that shares its version with a pinned one
SUBJECT = "主体"  # the built-in subject dimension
SELF = "self"  # the internal identifier of the person themself
SELF_ALIASES = ["本人", "self"]
KINDS = ("subject", "time", "source", "custom")
FORBIDDEN = set("|{}=\n")  # characters a dimension name or coordinate text may not contain


def crypto():
    """The parts of the `cryptography` library the vault uses, imported on first need."""
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except ImportError:
        raise MissingLibrary(
            "the Python library `cryptography` is not installed. Install it with the system package manager: "
            "`python-cryptography` (Arch), `python3-cryptography` (Debian, Ubuntu, Fedora)") from None
    return AESGCM, Scrypt, InvalidTag


def b64(data):
    return base64.b64encode(data).decode("ascii")


def unb64(text, length=None):
    """The bytes of a base64 field of the vault file, which must have the given length if one is given."""
    try:
        data = base64.b64decode(text, validate=True)
    except (ValueError, TypeError):
        raise Damaged(NOT_A_VAULT) from None
    if length is not None and len(data) != length:
        raise Damaged(NOT_A_VAULT)
    return data


def bound(purpose, *parts, fmt=OLD_FORMAT):
    """Associated data: what a ciphertext is tied to, encoded so that no two lists of parts collide.

    Wrapped keys and tags keep the format number 1 they were made with, so unlock entries, keyring
    entries and grants made before format 2 stay valid; items, subjects and the seal of a format 2
    vault use 2.
    """
    return json.dumps(["privfill", fmt, purpose, *parts], ensure_ascii=True, separators=(",", ":")).encode("ascii")


def canonical(data):
    """One fixed text for a JSON value, whatever the order its keys were written in."""
    return json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def fmt_of(vault):
    """The format of a parsed vault; an empty vault (no file yet) counts as the current one."""
    return vault.get("privfill_vault", FORMAT)


def attribute_of(entry):
    """The attribute of an item entry in either format: format 1 calls it the name."""
    return entry["attribute"] if "attribute" in entry else entry["name"]


def plain_name(text):
    """Whether text may be a dimension name or a coordinate text."""
    return isinstance(text, str) and bool(text) and not set(text) & FORBIDDEN


class Ambiguous(StoreError):
    """Several items match an item name and none of them is preferred."""

    code = 2


class Unlock:
    """One way of protecting the data key. A vault stores what wrap returns and hands it back to unwrap."""

    method = ""
    why_not = ""  # when not available: why, for the person

    def available(self):
        """Whether this method can be used on this machine now."""
        return True

    def forget(self, vault_id):
        """Drop anything kept outside the vault file for it, once the vault no longer uses this method."""

    def wrap(self, key, vault_id):
        """The unlock entry (a JSON object with "method") that protects key for this vault."""
        raise NotImplementedError

    def unwrap(self, entry, vault_id):
        """The data key from an unlock entry. Raises Locked if it cannot be recovered, Cancelled if the person gives up."""
        raise NotImplementedError


class PassphraseUnlock(Unlock):
    """The data key wrapped by a key derived from a passphrase with scrypt.

    ask(kind) asks the person and returns the passphrase, or None if they cancel. kind is "new"
    (choose one), "unlock" (enter it) or "retry" (the last one was wrong).
    """

    method = "passphrase"

    def __init__(self, ask, cost=COST):
        self.ask = ask
        self.cost = cost

    def wrap(self, key, vault_id):
        AESGCM, _, _ = crypto()
        passphrase = self.ask("new")
        if passphrase is None:
            raise Cancelled("the vault was not created")
        entry = {"method": self.method, "kdf": "scrypt", "n": self.cost, "r": 8, "p": 1,
                 "salt": b64(os.urandom(16)), "nonce": b64(os.urandom(NONCE_BYTES))}
        wrapped = AESGCM(self._derive(passphrase, entry)).encrypt(unb64(entry["nonce"]), key, self._bound(entry, vault_id))
        return dict(entry, wrapped_key=b64(wrapped))

    def unwrap(self, entry, vault_id):
        AESGCM, _, InvalidTag = crypto()
        try:
            nonce, wrapped = unb64(entry["nonce"], NONCE_BYTES), unb64(entry["wrapped_key"])
            aad = self._bound(entry, vault_id)
        except KeyError:
            raise Damaged(NOT_A_VAULT) from None
        for attempt in range(ATTEMPTS):
            passphrase = self.ask("retry" if attempt else "unlock")
            if passphrase is None:
                raise Cancelled("the vault was not unlocked")
            try:
                return AESGCM(self._derive(passphrase, entry)).decrypt(nonce, wrapped, aad)
            except InvalidTag:
                pass
        raise Locked("the vault was not unlocked: wrong passphrase")

    @staticmethod
    def _bound(entry, vault_id):
        return bound("key", vault_id, *(entry.get(k) for k in ("method", "kdf", "n", "r", "p", "salt")))

    @staticmethod
    def _derive(passphrase, entry):
        _, Scrypt, _ = crypto()
        n, r, p = entry.get("n"), entry.get("r"), entry.get("p")
        sane = entry.get("kdf") == "scrypt" and all(type(x) is int for x in (n, r, p)) \
            and 2 <= n <= MAX_COST and n & (n - 1) == 0 and (r, p) == (8, 1)
        if not sane:
            raise Damaged("the vault file names a key derivation this version does not support")
        return Scrypt(salt=unb64(entry.get("salt")), length=KEY_BYTES, n=n, r=r, p=p).derive(passphrase.encode("utf8"))


class VaultStore(Store):
    """Items in an encrypted vault file. Unlocks at most once, and only when a value is read or written.

    With history (the person's own vault), every save also keeps the file it replaces as an
    encrypted backup and records the vault's version outside the file, so that an older copy put
    in its place is noticed. Backups made by the manager are plain vault files without history.
    """

    def __init__(self, path, unlock, history=False, keep=KEEP_BACKUPS):
        """unlock is one Unlock method, or a list of them in order of preference: a new vault uses the
        first one available, and an existing vault is opened with the first enrolled one that works."""
        self.path = path
        self.label = os.path.basename(path)
        self.directory = os.path.dirname(path)
        self.unlocks = list(unlock) if isinstance(unlock, (list, tuple)) else [unlock]
        self.notice = None  # something the person should know about how the vault was set up
        self._holding = False  # whether this object holds the writers' lock
        self.history = history
        self.keep = keep
        self._data_key = None

    @property
    def unlock(self):
        """The preferred unlock method."""
        return self.unlocks[0]

    # Where things live.

    @property
    def state_path(self):
        return os.path.join(self.directory, STATE_FILE)

    @property
    def backup_dir(self):
        return os.path.join(self.directory, BACKUP_DIR)

    # The Store interface.

    def create(self):
        if os.path.exists(self.path):
            return False
        vault_id = os.urandom(16).hex()
        key = os.urandom(KEY_BYTES)
        usable = [u for u in self.unlocks if u.available()]
        if not usable:
            raise StoreError("no way to unlock a new vault is available: " + "; ".join(u.why_not for u in self.unlocks))
        if usable[0] is not self.unlocks[0]:
            self.notice = (f"{self.unlocks[0].why_not}, so the vault is protected by a {usable[0].method} instead; "
                           f"`privfill unlock add {self.unlocks[0].method}` switches later")
        vault = {"privfill_vault": FORMAT, "id": vault_id, "version": 1,
                 "unlock": [usable[0].wrap(key, vault_id)], "dimensions": [self._subject_dimension()],
                 "subjects": [], "items": []}
        vault["subjects"].append(self._subject(vault, key, SELF, SELF_ALIASES))
        vault["seal"] = self._seal(vault, key)
        os.makedirs(self.directory or ".", mode=0o700, exist_ok=True)
        with self._locked():
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:  # another process created it first
                return False
            with os.fdopen(fd, "w", encoding="utf8") as f:
                f.write(self._dump(vault))
                f.flush()
                os.fsync(f.fileno())
            fsync_dir_if_possible(self.directory or ".")
            self._remember(vault)
        self._data_key = key
        return True

    def names(self):
        """The attributes of all stored items, each once, in stored order. Needs no unlock."""
        return list(dict.fromkeys(attribute_of(e) for e in self._load()["items"]))

    def entries(self):
        """(attribute, type) of every attribute, in stored order; the type is that of its first item."""
        out = {}
        for e in self._load()["items"]:
            out.setdefault(attribute_of(e), e["type"])
        return list(out.items())

    def read(self, name):
        """The value of the person's own item of this attribute (the preferred one if there are several)."""
        vault = self._opened()
        entry = self._entry(vault, name)
        return None if entry is None else self._value(vault, entry)

    def write(self, name, value, type="text"):
        """Store the person's own item of this attribute: replace the one read() would give, or add one."""
        self.create()
        self._opened(migrate=True)  # unlock before taking the lock: the person may take a while at the dialog
        with self._locked():
            vault = self._opened(migrate=True)  # again, under the lock: another process may have saved meanwhile
            old = self._entry(vault, name)
            if old is None:  # no item of the person's own has this attribute, so this is the first: order 1
                entry, hidden = {"id": self._new_id(vault), "attribute": name, "coords": {}, "order": 1,
                                 "preferred": False}, {SUBJECT: SELF}
            else:  # a new value keeps the item's identity, coordinates, place and sensitivity
                entry = {k: old[k] for k in ("id", "attribute", "coords", "order", "preferred", "sensitivity") if k in old}
                hidden = self._hidden(vault, old)
            entry.update(type=type, updated=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            self._encrypt_item(vault, self._data_key, entry, value, hidden)
            if old is None:
                vault["items"].append(entry)
            else:
                vault["items"][vault["items"].index(old)] = entry
            self._save(vault)
        return old is not None

    def levels(self):
        """{attribute: sensitivity level}: the highest stored level, or default for the type, among its items. Needs no unlock."""
        from .sensitivity import higher

        out = {}
        for e in self._load()["items"]:
            level, name = self._level(e), attribute_of(e)
            out[name] = higher(out[name], level) if name in out else level
        return out

    def raise_level(self, name, level):
        """Raise the sensitivity of every item of this attribute that is lower than level. A level is
        never lowered this way. Returns True if anything changed."""
        from .sensitivity import LEVELS, higher

        def lower(e):
            return attribute_of(e) == name and self._level(e) != level and higher(self._level(e), level) == level

        if level not in LEVELS or not any(lower(e) for e in self._load()["items"]):
            return False
        self._opened()
        with self._locked():
            vault = self._opened()
            hit = [e for e in vault["items"] if lower(e)]
            for e in hit:
                e["sensitivity"] = level
            if hit:
                self._save(vault)
        return bool(hit)

    def tag(self, *parts):
        """A tag over parts made with the data key: proof that whoever wrote it could unlock the vault."""
        AESGCM, _, _ = crypto()
        vault = self._opened()
        nonce = os.urandom(NONCE_BYTES)
        return b64(nonce) + ":" + b64(AESGCM(self._data_key).encrypt(nonce, b"", bound("tag", vault["id"], *parts)))

    def check_tag(self, tag, *parts):
        AESGCM, _, InvalidTag = crypto()
        try:
            nonce, mac = tag.split(":")
            vault = self._opened()
            AESGCM(self._data_key).decrypt(unb64(nonce, NONCE_BYTES), unb64(mac), bound("tag", vault["id"], *parts))
            return True
        except (InvalidTag, ValueError, AttributeError, Damaged):
            return False

    def delete(self, name):
        """Remove the person's own item of this attribute (the one read() would give). Returns True if it was there."""
        if name not in self.names():
            return False
        self._opened()
        with self._locked():
            vault = self._opened()
            entry = self._entry(vault, name)
            if entry is None:
                return False
            vault["items"].remove(entry)
            self._save(vault)
        return True

    # Backups.

    def kept(self):
        """Every kept backup, newest first, as {label, version, saved, items, before_format_2}. Reads no value.

        The label names one backup for restore: `<version>` for a rotated backup, `<version>-format1`
        for the vault kept from before the upgrade to format 2. A rotated backup that shares its
        version with such a one (a vault made anew in the same place counts from 1 again) is
        `<version>-regular`, so neither hides the other.
        """
        names = self._backup_names()
        shared = {v for v, pin, _ in names if pin} & {v for v, pin, _ in names if not pin}
        out = []
        for version, pinned, path in names:
            try:
                with open(path, encoding="utf8") as f:
                    count = len(json.load(f)["items"])
            except (OSError, ValueError, KeyError, TypeError):
                count = None
            label = f"{version}{PINNED}" if pinned else f"{version}{REGULAR}" if version in shared else str(version)
            out.append({"label": label, "version": version, "items": count, "before_format_2": pinned,
                        "saved": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(path)))})
        return out

    def backups(self):
        """[(version, saved time, item count)] of every kept backup, newest first. Reads no value."""
        return [(b["version"], b["saved"], b["items"]) for b in self.kept()]

    def pinned(self):
        """The versions of the backups kept from before a migration to format 2. They are never rotated away."""
        return {version for version, pinned, _ in self._backup_names() if pinned}

    def _choose(self, which):
        """The path of the backup that which (a label, or a version number) names.

        A bare version names the only backup with it. If a pinned and a rotated backup share it, the
        one that belongs to the current vault is meant; when that cannot be told (the current vault
        is missing or damaged, or both or neither belong to it) the person has to name one.
        """
        m = BACKUP_LABEL.fullmatch(str(which))
        found = []
        if m:
            version, kind = int(m.group(1)), m.group(2)
            found = [(pin, path) for v, pin, path in self._backup_names() if v == version
                     and (kind is None or pin == (kind == PINNED))]
        if not found:
            raise StoreError("there is no backup of that version; `privfill restore` lists them")
        if len(found) > 1:
            current = self._current_id()
            mine = [f for f in found if current is not None and self._id_of(f[1]) == current]
            if len(mine) != 1:
                raise StoreError(f"two backups have version {version} and it cannot be told which belongs to this "
                                 f"vault: `privfill restore {version}{PINNED}` puts back the vault from before the "
                                 f"upgrade to format 2, `privfill restore {version}{REGULAR}` the other one")
            found = mine
        return found[0][1]

    def _current_id(self):
        """The identity of the current vault, if its file is there and in the vault format; else None."""
        if not os.path.exists(self.path):
            return None
        try:
            return self._parse(self.path)["id"]
        except Damaged:
            return None

    def restore(self, version):
        """Put the backup that version names (a number or a label, see kept) back in place, as a new
        version. Returns its item count.

        Works when the current vault is damaged or missing too: the backup's own unlock entry is used.
        A backup in format 1 is put back as it is, so an earlier version of privfill can open it; this
        version migrates it again the next time it unlocks the vault.
        """
        backup = self._parse(self._choose(version))
        os.makedirs(self.directory or ".", mode=0o700, exist_ok=True)
        with self._locked():
            try:
                current = self._load()
            except Damaged:
                current = None
            if current and current.get("items") is not None and "id" in current and current["id"] != backup["id"]:
                raise Damaged("that backup belongs to another vault")
            if self._data_key is None:
                self._data_key = self._unwrap(backup)
            self._check_seal(backup)
            newest = max(self._seen(backup["id"]), current.get("version", 0) if current else 0)
            backup["version"] = newest  # _save counts it up
            self._save(backup)
        if fmt_of(backup) == OLD_FORMAT:
            self.notice = (f"the restored vault is in format {OLD_FORMAT}: an earlier version of privfill can open it, "
                           f"and this version migrates it to format {FORMAT} again the next time it unlocks it")
        return len(backup["items"])

    # Inside.

    def _opened(self, migrate=None):
        """The vault, unlocked and with its seal checked. A format 1 vault is migrated first when migrate
        is true; by default the person's own vault (one with history) is, and a backup file is not."""
        vault = self._load()
        if self._data_key is None:
            if "unlock" not in vault:  # no vault yet: nothing to unlock
                return vault
            self._data_key = self._unwrap(vault)
        self._check_seal(vault)
        if fmt_of(vault) == OLD_FORMAT and (self.history if migrate is None else migrate):
            vault = self._migrate()
        return vault

    # Migration from format 1.

    def _migrate(self):
        """Rewrite the format 1 vault in format 2, under the writers' lock. Returns the vault as now stored.

        Every item is read back the way the commands will read it and compared before anything is
        written; on any difference nothing changes. With history, the format 1 file is kept as a
        pinned backup first. If another process migrated the vault meanwhile, its result is used.
        """
        with self._locked():
            vault = self._load()  # again, under the lock: another process may have migrated or saved meanwhile
            self._check_seal(vault)
            if fmt_of(vault) != OLD_FORMAT:
                return vault
            try:
                raw = self._bytes(self.path)  # the very bytes that were checked: these are what the backup must hold
            except OSError:
                raise Damaged(NOT_MIGRATED) from None
            if self._parse_bytes(raw) != vault:
                raise Damaged("the vault file changed while it was being upgraded to format 2; nothing was changed")
            before = vault["version"]
            upgraded = self._upgraded(vault)
            if self.history:
                self._pin(raw, before)  # raises, having changed nothing, unless the copy is on disk
            try:
                self._save(upgraded, backup=False)  # the pinned copy is its backup
            finally:
                # Said whenever the file was replaced, also if a later step of the save failed.
                if self.history and self._id_of(self.path) == vault["id"] and self._format_on_disk() == FORMAT:
                    self.notice = (f"the vault was upgraded to format {FORMAT}; the file it replaced is kept as "
                                   f"backup {before}{PINNED} (`privfill restore {before}{PINNED}` puts it back)")
        return upgraded

    def _format_on_disk(self):
        """The format number the vault file claims, or None if it cannot be read. Decides only whether
        the upgrade is reported, never what is written."""
        try:
            return json.loads(self._bytes(self.path).decode("utf8")).get("privfill_vault")
        except (OSError, ValueError, AttributeError):
            return None

    def _pin(self, raw, version):
        """Keep the format 1 file as backups/vault-<version>-format1.json, before it is replaced.

        The copy is made from the file, flushed to disk, read back and compared with raw, the bytes the
        migration checked. Its directory entry must be durable too: the backups directory, and the
        vault's directory that holds it, are synced, and a failure to sync either counts (unlike for
        other writes, where a file system that cannot sync a directory is tolerated). On any failure
        the copy is removed and Damaged raised, so the migration stops with the old file untouched.
        An existing pinned backup is never overwritten; one with the same bytes is reused, once it
        is synced the same way.
        """
        target = os.path.join(self.backup_dir, f"vault-{version}{PINNED}.json")
        created = False
        try:
            os.makedirs(self.backup_dir, mode=0o700, exist_ok=True)
            fsync_dir(self.directory or ".")  # the backups directory's own entry
            if os.path.exists(target):
                if self._bytes(target) == raw:  # kept already, by an earlier attempt: make sure it is on disk
                    with open(target, "rb") as f:
                        os.fsync(f.fileno())
                    fsync_dir(self.backup_dir)
                    return
                raise Damaged(f"the vault was not upgraded to format 2: a different backup {version}{PINNED} "
                              "already exists and is never overwritten; move it out of the backups directory "
                              "and try again. Nothing was changed")

            def w(tmp):
                shutil.copyfile(self.path, tmp)

            created = True
            atomic_write(target, w, strict=True)
            os.chmod(target, 0o600)
            if self._bytes(target) != raw:
                raise OSError("the backup does not hold the file that was checked")
        except OSError:
            if created:
                with contextlib.suppress(OSError):
                    os.unlink(target)
            raise Damaged(NOT_MIGRATED) from None

    def _upgraded(self, vault):
        """The format 2 form of a format 1 vault, in memory. Each item keeps its name as its attribute,
        its type, update time and sensitivity, and gets the subject self, order 1 and no preferred mark."""
        new = {"privfill_vault": FORMAT, "id": vault["id"], "version": vault["version"],
               "unlock": self._unlock_entries(vault), "dimensions": [self._subject_dimension()],
               "subjects": [], "items": []}
        new["subjects"].append(self._subject(new, self._data_key, SELF, SELF_ALIASES))
        values = []
        for old in vault["items"]:
            value = self._value(vault, old)
            entry = {"id": self._new_id(new), "attribute": old["name"], "type": old["type"], "updated": old["updated"]}
            if "sensitivity" in old:
                entry["sensitivity"] = old["sensitivity"]
            entry.update(coords={}, order=1, preferred=False)
            self._encrypt_item(new, self._data_key, entry, value, {SUBJECT: SELF})
            new["items"].append(entry)
            values.append(value)
        # Read everything back the way the commands will, before anything is written.
        found = [self._entry(new, old["name"]) for old in vault["items"]]
        same = self._valid(new) and None not in found and [self._value(new, e) for e in found] == values \
            and self.levels_of(new) == self.levels_of(vault)
        if not same:
            raise Damaged("the vault could not be migrated to format 2: an item did not read back the same; "
                          "nothing was changed")
        return new

    @classmethod
    def levels_of(cls, vault):
        """[(attribute, sensitivity level)] of every item, in stored order."""
        return [(attribute_of(e), cls._level(e)) for e in vault["items"]]

    # Items.

    @staticmethod
    def _level(entry):
        from .sensitivity import default_level

        return entry.get("sensitivity") or default_level(entry["type"])

    @staticmethod
    def _new_id(vault):
        taken = {e.get("id") for e in vault["items"]}
        while True:
            item_id = os.urandom(8).hex()
            if item_id not in taken:
                return item_id

    def _entry(self, vault, name):
        """The person's own item of this attribute: the only one, or the preferred one among several.
        None if there is none; Ambiguous if several match and none is preferred. Needs the key in format 2."""
        found = [e for e in vault["items"]
                 if attribute_of(e) == name and self._hidden(vault, e).get(SUBJECT, SELF) == SELF]
        if len(found) <= 1:
            return found[0] if found else None
        preferred = [e for e in found if e.get("preferred") is True]
        if len(preferred) == 1:
            return preferred[0]
        raise Ambiguous(f"several items of '{name}' match and none of them is preferred")

    @staticmethod
    def _identity(entry):
        """What an item's ciphertexts are tied to in format 2, besides the vault."""
        return [entry["id"], entry["attribute"], entry["type"], entry["updated"],
                sorted([k, v] for k, v in entry["coords"].items()), entry["order"], entry["preferred"]]

    @classmethod
    def _bound(cls, vault, entry, purpose="item"):
        if fmt_of(vault) == OLD_FORMAT:
            return bound("item", vault["id"], entry["name"], entry["type"], entry["updated"])
        return bound(purpose, vault["id"], *cls._identity(entry), fmt=FORMAT)

    def _encrypt_item(self, vault, key, entry, value, hidden):
        """Encrypt value and the hidden coordinates into entry, under associated data that covers the
        rest of the entry. Call after every other field of the entry is set."""
        AESGCM, _, _ = crypto()
        nonce = os.urandom(NONCE_BYTES)
        entry["hidden"] = {"nonce": b64(nonce), "ciphertext": b64(AESGCM(key).encrypt(
            nonce, canonical(hidden).encode("ascii"), self._bound(vault, entry, "coords")))}
        nonce = os.urandom(NONCE_BYTES)
        entry.update(nonce=b64(nonce), ciphertext=b64(
            AESGCM(key).encrypt(nonce, value.encode("utf8"), self._bound(vault, entry))))

    def _value(self, vault, entry):
        AESGCM, _, InvalidTag = crypto()
        try:
            return AESGCM(self._data_key).decrypt(unb64(entry["nonce"], NONCE_BYTES), unb64(entry["ciphertext"]),
                                                  self._bound(vault, entry)).decode("utf8")
        except InvalidTag:
            raise Damaged(f"the item '{attribute_of(entry)}' cannot be decrypted: "
                          "the vault file was altered or is damaged") from None

    def _hidden(self, vault, entry):
        """The hidden coordinates of an item, {dimension: coordinate}. A format 1 item belongs to the person."""
        if fmt_of(vault) == OLD_FORMAT:
            return {SUBJECT: SELF}
        AESGCM, _, InvalidTag = crypto()
        hidden = entry["hidden"]
        try:
            data = json.loads(AESGCM(self._data_key).decrypt(unb64(hidden["nonce"], NONCE_BYTES),
                                                             unb64(hidden["ciphertext"]),
                                                             self._bound(vault, entry, "coords")))
        except InvalidTag:
            raise Damaged(f"the coordinates of the item '{attribute_of(entry)}' cannot be decrypted: "
                          "the vault file was altered or is damaged") from None
        except ValueError:
            data = None
        if not (isinstance(data, dict) and all(plain_name(k) and plain_name(v) for k, v in data.items())):
            raise Damaged(f"the coordinates of the item '{attribute_of(entry)}' are not readable")
        return data

    # Subjects and dimensions.

    @staticmethod
    def _subject_dimension():
        return {"name": SUBJECT, "kind": "subject", "hidden": True}

    @staticmethod
    def _subject(vault, key, subject_id, aliases):
        """A subjects table entry: the internal identifier in the clear, the aliases encrypted."""
        AESGCM, _, _ = crypto()
        nonce = os.urandom(NONCE_BYTES)
        return {"id": subject_id, "nonce": b64(nonce), "aliases": b64(AESGCM(key).encrypt(
            nonce, canonical(aliases).encode("ascii"), bound("subject", vault["id"], subject_id, fmt=FORMAT)))}

    def aliases(self, subject_id):
        """The aliases of one subject, decrypted. For the person's own windows only: never print them."""
        AESGCM, _, InvalidTag = crypto()
        vault = self._opened()
        if fmt_of(vault) == OLD_FORMAT:
            return list(SELF_ALIASES) if subject_id == SELF else None
        entry = next((s for s in vault.get("subjects", []) if s["id"] == subject_id), None)
        if entry is None:
            return None
        try:
            aliases = json.loads(AESGCM(self._data_key).decrypt(unb64(entry["nonce"], NONCE_BYTES), unb64(entry["aliases"]),
                                                                bound("subject", vault["id"], subject_id, fmt=FORMAT)))
        except InvalidTag:
            raise Damaged("a subject's aliases cannot be decrypted: the vault file was altered or is damaged") from None
        if not (isinstance(aliases, list) and all(plain_name(a) for a in aliases)):
            raise Damaged("a subject's aliases are not readable")
        return aliases

    def dimensions(self):
        """[(name, kind, hidden)] of the vault's dimensions. Needs no unlock; a format 1 vault has only the subject."""
        vault = self._load()
        if fmt_of(vault) == OLD_FORMAT or "dimensions" not in vault:
            d = self._subject_dimension()
            return [(d["name"], d["kind"], d["hidden"])]
        return [(d["name"], d["kind"], d["hidden"]) for d in vault["dimensions"]]

    # Unlock methods.

    @staticmethod
    def _unlock_entries(vault):
        """The vault's unlock entries; a vault from before several methods existed has one, unlisted."""
        return vault["unlock"] if isinstance(vault["unlock"], list) else [vault["unlock"]]

    def _unwrap(self, vault):
        """The data key, from the first enrolled method that works here. Cancelling stops at once."""
        entries = {e.get("method"): e for e in self._unlock_entries(vault)}
        failure = None
        for u in self.unlocks:
            if u.method not in entries:
                continue
            if not u.available():
                failure = failure or Locked(f"the vault was not unlocked: {u.why_not}")
                continue
            try:
                return u.unwrap(entries[u.method], vault["id"])
            except Locked as e:
                if getattr(u, "method", "") == "passphrase":
                    raise
                failure = e  # e.g. the keyring lost its entry: another enrolled method may still work
        raise failure or Damaged("the vault uses an unlock method this version does not support")

    def methods(self):
        """The unlock methods enrolled in the vault, in stored order. Needs no unlock."""
        vault = self._load()
        return [e.get("method") for e in self._unlock_entries(vault)] if "unlock" in vault else []

    def enroll(self, unlock):
        """Add this unlock method to the vault, or replace its entry (a new passphrase). Items are not touched."""
        if not unlock.available():
            raise StoreError(f"cannot use the {unlock.method}: {unlock.why_not}")
        self._opened()  # unlock with a method already enrolled first
        with self._locked():
            vault = self._opened()
            entry = unlock.wrap(self._data_key, vault["id"])
            vault["unlock"] = [e for e in self._unlock_entries(vault) if e.get("method") != unlock.method] + [entry]
            self._save(vault)

    def withdraw(self, method):
        """Remove an unlock method from the vault. The last one cannot be removed."""
        self._opened()
        with self._locked():
            vault = self._opened()
            kept = [e for e in self._unlock_entries(vault) if e.get("method") != method]
            if len(kept) == len(self._unlock_entries(vault)):
                raise StoreError(f"the vault has no {method} to remove")
            if not kept:
                raise StoreError("that is the vault's only way to unlock; add another one first")
            vault["unlock"] = kept
            self._save(vault)
        for u in self.unlocks:
            if u.method == method:
                u.forget(vault["id"])

    @contextlib.contextmanager
    def _locked(self):
        """Hold the writers' lock on the vault. Readers need none: the file is only ever replaced whole."""
        os.makedirs(self.directory or ".", mode=0o700, exist_ok=True)
        if self._holding:  # flock is not re-entrant across file descriptors
            yield
            return
        fd = os.open(self.path + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._holding = True
            yield
        finally:
            self._holding = False
            os.close(fd)

    # The seal.

    @staticmethod
    def _manifest(vault):
        """What the seal covers. Format 2: everything in the file but the seal itself. Format 1: the
        identity, the version, the unlock entry and every item as stored."""
        if fmt_of(vault) != OLD_FORMAT:
            return bound("seal", vault["id"], canonical({k: v for k, v in vault.items() if k != "seal"}), fmt=FORMAT)
        items = [[e[k] for k in ("name", "type", "updated", "nonce", "ciphertext")]
                 + ([e["sensitivity"]] if "sensitivity" in e else []) for e in vault["items"]]
        unlock = json.dumps(vault["unlock"], sort_keys=True, ensure_ascii=True)
        return bound("seal", vault["id"], vault["version"], unlock, items)

    def _seal(self, vault, key):
        AESGCM, _, _ = crypto()
        nonce = os.urandom(NONCE_BYTES)
        return {"nonce": b64(nonce), "tag": b64(AESGCM(key).encrypt(nonce, b"", self._manifest(vault)))}

    def _check_seal(self, vault):
        """The seal ties the item list and the version together, so no item can be removed, added or
        rolled back on its own, and the version cannot be raised without the data key. In format 2 it
        covers the dimensions, the subjects and every field of every item too."""
        AESGCM, _, InvalidTag = crypto()
        seal = vault.get("seal")
        if seal is None and fmt_of(vault) == OLD_FORMAT and vault.get("version", 0) == 0:
            return  # written before seals existed; the next save seals it
        try:
            AESGCM(self._data_key).decrypt(unb64(seal["nonce"], NONCE_BYTES), unb64(seal["tag"]), self._manifest(vault))
        except (InvalidTag, KeyError, TypeError):
            raise Damaged("the vault file was altered: its item list or version does not match its seal") from None

    # The file.

    def _valid(self, vault):
        """Whether a parsed vault has the shape of its format. Values are not looked at."""
        version = vault.get("version")
        if not (isinstance(vault.get("id"), str) and isinstance(vault.get("unlock"), (dict, list))
                and isinstance(vault.get("items"), list) and all(isinstance(e, dict) for e in vault["items"])
                and self._unlock_entries(vault) and all(isinstance(e, dict) for e in self._unlock_entries(vault))
                and type(version) is int and version >= 0):
            return False
        if fmt_of(vault) == OLD_FORMAT:
            names = [e["name"] for e in vault["items"]]
            return all(isinstance(e[k], str) for e in vault["items"]
                       for k in ("name", "type", "updated", "nonce", "ciphertext")) and len(set(names)) == len(names)
        dims, subjects = vault["dimensions"], vault["subjects"]
        if not (isinstance(dims, list) and isinstance(subjects, list)
                and all(isinstance(d, dict) and set(d) == {"name", "kind", "hidden"} and plain_name(d["name"])
                        and d["kind"] in KINDS and isinstance(d["hidden"], bool) for d in dims)
                and all(isinstance(s, dict) and set(s) == {"id", "nonce", "aliases"}
                        and all(isinstance(s[k], str) for k in s) for s in subjects)):
            return False
        visible = {d["name"] for d in dims if not d["hidden"]}
        dim_names, subject_ids = [d["name"] for d in dims], [s["id"] for s in subjects]
        if len(set(dim_names)) != len(dim_names) or len(set(subject_ids)) != len(subject_ids) \
                or SELF not in subject_ids or (SUBJECT, "subject") not in [(d["name"], d["kind"]) for d in dims]:
            return False
        ids = [e.get("id") for e in vault["items"]]
        return len(set(ids)) == len(ids) and all(self._valid_item(e, visible) for e in vault["items"])

    @staticmethod
    def _valid_item(e, visible):
        known = {"id", "attribute", "type", "updated", "coords", "order", "preferred", "hidden", "nonce", "ciphertext"}
        return set(e) - {"sensitivity"} == known \
            and all(isinstance(e[k], str) for k in ("id", "attribute", "type", "updated", "nonce", "ciphertext")) \
            and isinstance(e.get("sensitivity", ""), str) \
            and isinstance(e["coords"], dict) and set(e["coords"]) <= visible \
            and all(plain_name(v) for v in e["coords"].values()) \
            and type(e["order"]) is int and e["order"] >= 1 and isinstance(e["preferred"], bool) \
            and isinstance(e["hidden"], dict) and set(e["hidden"]) == {"nonce", "ciphertext"} \
            and all(isinstance(v, str) for v in e["hidden"].values())

    def _parse(self, path):
        try:
            data = self._bytes(path)
        except OSError:
            raise Damaged("the vault file cannot be read") from None
        return self._parse_bytes(data)

    @staticmethod
    def _bytes(path):
        with open(path, "rb") as f:
            return f.read()

    def _parse_bytes(self, data):
        """The vault in data (the bytes of a vault file), checked for shape. Raises Damaged if it is not one."""
        try:
            vault = json.loads(data.decode("utf8"))
            known = vault["privfill_vault"]
            if known == OLD_FORMAT:
                vault.setdefault("version", 0)
            ok = type(known) is int and known in (OLD_FORMAT, FORMAT) and self._valid(vault)
        except (ValueError, KeyError, TypeError, AttributeError):
            known, ok = None, False
        if not ok and type(known) is int and known > FORMAT:
            raise Damaged("the vault file is in a newer format than this version of privfill reads; update privfill")
        if not ok:
            raise Damaged(NOT_A_VAULT)
        if not {e.get("method") for e in self._unlock_entries(vault)} & {u.method for u in self.unlocks}:
            raise Damaged("the vault uses an unlock method this version does not support")
        return vault

    def _load(self):
        """The parsed vault file, checked for shape and against rollback; an empty vault if there is no file."""
        if not os.path.exists(self.path):
            return {"items": []}
        vault = self._parse(self.path)
        behind = self.history and vault["version"] < self._seen(vault["id"])
        if behind and not self._holding:
            # A writer may have saved between the two reads: read both again while no writer can.
            with self._locked():
                vault = self._parse(self.path)
                behind = vault["version"] < self._seen(vault["id"])
        if behind:
            raise Damaged("the vault is older than the newest one saved on this machine; it may have been "
                          "replaced by an older copy. `privfill restore` lists the backups")
        return vault

    def _seen(self, vault_id):
        """The newest version of this vault saved on this machine, or 0."""
        try:
            with open(self.state_path, encoding="utf8") as f:
                seen = json.load(f).get(vault_id, 0)
            return seen if type(seen) is int else 0
        except (OSError, ValueError, AttributeError):
            return 0

    def _remember(self, vault):
        if not self.history:
            return
        try:
            with open(self.state_path, encoding="utf8") as f:
                state = json.load(f)
            state = state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            state = {}
        state[vault["id"]] = max(vault["version"], state.get(vault["id"], 0) if type(state.get(vault["id"])) is int else 0)

        def w(tmp):
            with open(tmp, "w", encoding="utf8") as f:
                json.dump(state, f)

        atomic_write(self.state_path, w)
        os.chmod(self.state_path, 0o600)

    def _backup_names(self):
        """[(version, pinned, path)] of every backup file, newest first."""
        try:
            names = os.listdir(self.backup_dir)
        except OSError:
            return []
        found = [(int(m.group(1)), bool(m.group(2)), os.path.join(self.backup_dir, n))
                 for n in names if (m := BACKUP_NAME.fullmatch(n))]
        return sorted(found, reverse=True)

    @staticmethod
    def _id_of(path):
        """The identity a vault file claims, without checking anything else; None if it has none."""
        try:
            with open(path, encoding="utf8") as f:
                found = json.load(f).get("id")
            return found if isinstance(found, str) else None
        except (OSError, ValueError, AttributeError):
            return None

    def _keep_backup(self):
        """Copy the file about to be replaced into the backups, and drop the oldest rotated ones beyond
        the limit. A pinned backup (the format 1 file before a migration) is never dropped."""
        if not self.history or self.keep <= 0 or not os.path.exists(self.path):
            return
        try:
            version = self._parse(self.path)["version"]
        except Damaged:
            return  # a damaged file is not worth keeping as a backup
        os.makedirs(self.backup_dir, mode=0o700, exist_ok=True)
        target = os.path.join(self.backup_dir, f"vault-{version}.json")

        def w(tmp):
            shutil.copyfile(self.path, tmp)

        atomic_write(target, w)
        os.chmod(target, 0o600)
        for _, old in [(v, p) for v, pin, p in self._backup_names() if not pin][self.keep:]:
            os.unlink(old)

    def _clean_temporaries(self):
        """Remove temporary files a crashed writer left (they hold only ciphertext). Called under the lock."""
        prefix = temp_prefix(self.path)
        for n in os.listdir(self.directory or "."):
            if n.startswith(prefix):
                try:
                    os.unlink(os.path.join(self.directory or ".", n))
                except OSError:
                    pass

    @staticmethod
    def _dump(vault):
        return json.dumps(vault, ensure_ascii=False, indent=1) + "\n"

    def _save(self, vault, backup=True):
        """Write the vault as its next version. Called under the lock, with the data key known."""
        self._clean_temporaries()
        vault["version"] = vault.get("version", 0) + 1
        vault["seal"] = self._seal(vault, self._data_key)
        if backup:
            self._keep_backup()

        def w(tmp):
            with open(tmp, "w", encoding="utf8") as f:
                f.write(self._dump(vault))

        atomic_write(self.path, w)
        os.chmod(self.path, 0o600)
        self._remember(vault)
