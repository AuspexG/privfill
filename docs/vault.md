# The vault

Items are kept in an encrypted vault: one file, `~/.privfill/vault.json` unless `PRIVFILL_VAULT` names another path. This page describes the file format and states what the encryption does and does not protect. The code is `privfill/vault.py`.

## Format

The vault is a JSON file with mode 600 in a directory with mode 700. This is format 2; a vault in format 1 is migrated the first time it is unlocked (see [Migration from format 1](#migration-from-format-1)).

```json
{
 "privfill_vault": 2,
 "id": "3f0c...  32 hex characters, random, the vault identity",
 "version": 7,
 "unlock": [
  {
   "method": "keyring",
   "nonce": "base64, 12 bytes",
   "wrapped_key": "base64, the data key encrypted under the secret kept in the desktop keyring"
  },
  {
   "method": "passphrase",
   "kdf": "scrypt", "n": 131072, "r": 8, "p": 1,
   "salt": "base64, 16 bytes",
   "nonce": "base64, 12 bytes",
   "wrapped_key": "base64, the data key encrypted under the passphrase-derived key"
  }
 ],
 "dimensions": [
  {"name": "主体", "kind": "subject", "hidden": true}
 ],
 "subjects": [
  {"id": "self", "nonce": "base64, 12 bytes", "aliases": "base64, the subject's aliases, encrypted"}
 ],
 "items": [
  {
   "id": "9a1b...  16 hex characters, random, the item identity",
   "attribute": "date of birth",
   "type": "date",
   "updated": "2026-01-02T03:04:05Z",
   "sensitivity": "high   (optional; absent means the default for the type, see PROTOCOL.md 2.4)",
   "coords": {},
   "order": 1,
   "preferred": false,
   "hidden": {"nonce": "base64, 12 bytes", "ciphertext": "base64, the hidden coordinates, encrypted"},
   "nonce": "base64, 12 bytes",
   "ciphertext": "base64, the value and its authentication tag"
  }
 ],
 "seal": {"nonce": "base64, 12 bytes", "tag": "base64, 16 bytes"}
}
```

| Part | How it is made |
|---|---|
| Data key | 32 random bytes, generated when the vault is created. It encrypts every item and never changes. |
| Item | One value with an attribute and coordinates (terms as in `GLOSSARY.md`). The value as UTF-8 is encrypted with AES-256-GCM under the data key and a fresh random nonce each time it is written. The associated data is the JSON array `["privfill", 2, "item", vault id, item id, attribute, type, updated, coords, order, preferred]`, where `coords` is the list of `[dimension, coordinate]` pairs of `coords`, sorted. |
| Coordinates | Coordinates on a visible dimension are stored readable in `coords`. Coordinates on a hidden dimension are encrypted together in `hidden`, as a JSON object, under their own nonce and the associated data `["privfill", 2, "coords", ...]` with the same parts as the value. Matching an item decrypts its coordinates, never its value. An item without a coordinate on the subject dimension belongs to the person (`self`). |
| Order, preferred | `order` counts from 1 among the items of one attribute and subject; `preferred` marks the item used when several match. Both are in the associated data. |
| Subjects | One entry per subject: an internal identifier in the clear (`self` is the person) and the subject's aliases as an encrypted JSON list, with the associated data `["privfill", 2, "subject", vault id, subject id]`. Items name their subject by the identifier, never by an alias. |
| Dimensions | Name, kind (`subject`, `time`, `source` or `custom`) and whether the dimension is hidden. The subject dimension `主体` is always there and hidden by default. A name or coordinate may not contain `\|`, `{`, `}`, `=` or a newline. |
| Keyring secret | 32 random bytes kept in the desktop keyring (Secret Service) under the attributes `application = privfill`, `vault = <id>`. It wraps the data key; the associated data is `["privfill", 1, "key", id, "keyring"]`. |
| Unlock key | Derived from the passphrase with scrypt (`n` = 2^17, `r` = 8, `p` = 1: about 128 MiB of memory per guess) and a random salt. |
| Wrapped key | The data key encrypted with AES-256-GCM under the unlock key. The associated data is `["privfill", 1, "key", id, method, kdf, n, r, p, salt]`. Wrapped keys keep the number 1 they were made with, so the migration leaves them as they are. |
| Version | Counts up by one on every save. |
| Seal | An AES-256-GCM tag under the data key over `["privfill", 2, "seal", id, <the whole file but the seal, as canonical JSON>]`: sorted keys, ASCII escapes, no spaces. Nothing in the file can be changed, added or removed without the data key, including a sensitivity level, a dimension's visibility or a subject. It is checked whenever the vault is unlocked. |

Three things follow from this layout.

- **Each item stands alone.** A command decrypts only the items it uses: the coordinates of the items of one attribute to find the right one, and that one value. A render that fills one placeholder decrypts one value.
- **Nothing can be moved.** Because the vault identity, the item identity, the attribute, the type, the update time, the visible coordinates, the order and the preferred mark are part of what is authenticated, changing any of them, moving one of them to another item, or putting one item's ciphertext or hidden coordinates under another item or into another vault, makes decryption fail, even for someone who could seal the file again. The command stops with exit code 1 and names the attribute.
- **Unlock methods can change.** Each entry in `unlock` wraps the same data key, so adding, removing or changing a method rewrites `unlock` (in one atomic save, covered by the seal) and leaves every item as it is. A method is a class with `wrap` and `unwrap`; see `Unlock` in `privfill/vault.py` and `KeyringUnlock` in `privfill/keyring.py`.

- **The file is sealed.** The seal covers every item and the version together, so removing, adding or reordering an entry, or raising the version, makes every command that unlocks the vault stop with exit code 1.

Attributes, types, update times and visible coordinates are stored readable, so `privfill keys` works without the passphrase and without the encryption library. They are checked when an item is decrypted and by the seal, not when they are listed.

Until later versions let commands ask for coordinates, every command reads and writes the person's own item of an attribute: the only one, or the preferred one if there are several. If several match and none is preferred, the command stops with exit code 2 and names the attribute.

### Migration from format 1

Format 1 stored one item per name (`"name"` instead of `"attribute"`), with no coordinates, order, preferred mark, subjects or dimensions; its item associated data was `["privfill", 1, "item", id, name, type, updated]` and its seal covered the identity, version, unlock entries and items only.

The first command of this version that unlocks a format 1 vault migrates it, before it does anything else:

1. It checks the format 1 seal. A vault that fails it is not migrated: the command stops with exit code 1 and the file stays as it is, so a change made without the key is never sealed over.
2. It takes the writers' lock and reads the file again. If another process migrated it meanwhile, that result is used and nothing else happens: two commands unlocking an old vault at once migrate it once.
3. It builds the format 2 vault in memory: each item keeps its name as its attribute, its type, update time and sensitivity, gets a new item identity, the subject `self`, order 1 and no preferred mark, and is encrypted again under the new associated data. The identity, the version and the unlock entries are kept, so the keyring entry, the passphrase and any confirmation granted before the migration still work. The subjects table gets `self` with the aliases `本人` and `self`.
4. It reads every item of the new vault back the way the commands will, and compares it with the old value, the attribute list and the sensitivity levels. On any difference it stops with exit code 1 and changes nothing.
5. It copies the format 1 file to `backups/vault-<version>-format1.json`, flushes the copy to disk, renames it into place, syncs the backups directory (and, before that, the vault's directory that holds it), reads the copy back and compares it with the bytes it checked in step 1. If any of these steps fails, it removes the copy and stops with exit code 1; the old file stays as it is and no note claims a backup. The only failure tolerated is a file system saying it cannot sync a directory at all (`EINVAL`, `ENOTSUP`, `EOPNOTSUPP`, `ENOSYS`); an error such as `EIO` stops the migration. A pinned backup that already exists under that name is never overwritten: if it holds the same bytes (an earlier attempt), it is synced again the same way before it is relied on; if it holds another file, the migration stops and asks for it to be moved away.
6. Only then does it save the format 2 vault as the next version, in one atomic replace.

The command then prints a line starting with `Note:` that names the backup, also when the command itself fails afterwards (for example `unlock remove` refusing to remove the last method). Every existing placeholder fills as before. Listing (`keys`) needs no unlock and does not migrate. A backup file made by the manager's export in format 1 is read as it is when imported and is never rewritten.

**Going back.** The format 1 backup is never rotated away, unlike the five newest backups. `privfill restore <version>-format1` (or `privfill restore <version>` when no other backup has that number) puts it back as it was, in format 1, as a new version; an earlier version of privfill can then open it. This version migrates it again the next time it unlocks the vault, and what was saved after the migration is then gone (the migrated vault is kept as a backup in turn). The format 1 backup is ciphertext under the same data key; delete it by hand once it is no longer wanted.

## Unlocking

A vault can be unlocked by the desktop keyring, by a passphrase, or by either.

**Keyring (the default).** A new vault uses the desktop keyring (GNOME Keyring, KWallet or another Secret Service) when one can be reached, and the person types nothing. The keyring itself is unlocked by logging in to the desktop. It needs the Python library `secretstorage` (`python-secretstorage` on Arch, `python3-secretstorage` on Debian, Ubuntu and Fedora). When no keyring can be reached, a new vault is protected by a passphrase instead and the command says so in a line starting with `Note:`.

**Passphrase.** Typed by the person into a local dialog, never on a command line and never by the assistant. A new passphrase is asked twice. A command that reads or writes a value asks once per run; three wrong answers end the command with exit code 5, and closing the dialog ends it with exit code 3. In both cases nothing is changed.

**Both.** A command tries the keyring first and the passphrase second. Enrolling both is the way to recover if the keyring entry is lost (a new desktop profile, a reinstalled system): the passphrase still opens the vault, and `unlock add keyring` puts a new entry in the keyring.

```
privfill.py unlock                     which methods the vault has; whether a keyring is reachable
privfill.py unlock add keyring         also unlock by the keyring
privfill.py unlock add passphrase      also unlock by a passphrase (asked twice)
privfill.py unlock change passphrase   replace the passphrase
privfill.py unlock remove keyring      stop using the keyring, and delete its entry
privfill.py unlock remove passphrase   stop using the passphrase
```

Each of these opens the vault with a method it already has, rewraps the data key and saves once; the last method cannot be removed. The keyring secret and the passphrase are never printed, logged or written outside the keyring and the dialog.

There is no other recovery. If every enrolled method is lost (the passphrase forgotten and the keyring entry gone), the values are lost and the details have to be entered again into a new vault.

**What the keyring trades.** Any program running as you while the desktop session is unlocked can ask the keyring for the secret, and with it decrypt the vault. That includes an assistant's shell commands. The guard denies the obvious ways (`secret-tool`, `secretstorage`, the Secret Service D-Bus name; see `docs/guard.md`), but it judges command text and cannot stop a program that hides what it does. If that is not acceptable, use a passphrase only: `unlock add passphrase`, then `unlock remove keyring`.

### Checking the keyring on a real desktop

The tests use a fake keyring. To check the real one once, with a throwaway vault:

1. `export PRIVFILL_VAULT=/tmp/privfill-check/vault.json`
2. `python3 privfill.py unlock`: it should say `Desktop keyring: available.` If not, the reason follows.
3. `python3 privfill.py add nickname` and type a made-up nickname. No passphrase dialog should appear.
4. Open the desktop's keyring manager (Seahorse, KWalletManager): an entry named `privfill vault unlock key` should be there.
5. `python3 privfill.py unlock add passphrase` (choose any passphrase), then delete the entry in the keyring manager, then fill a file with `{{nickname}}` through `render`: the passphrase dialog should now appear and the render should work.
6. `python3 privfill.py unlock remove passphrase` should refuse only if it is the last method; afterwards remove `/tmp/privfill-check`.

## Durability

| Risk | What the program does |
|---|---|
| Two commands write at once | Writers take an exclusive lock on `vault.json.lock` and read the vault again under it, so both entries are stored. Unlocking happens before the lock is taken, so a passphrase dialog never holds up another writer. |
| A crash or power loss in the middle of a write | The new vault is written to a temporary file in the same directory, flushed to disk, renamed over the old one, and the directory is flushed. A crash leaves the old vault or the new one, never a mix. A temporary file a crash left behind holds only ciphertext and is removed by the next write. |
| The vault is replaced by an older copy | `vault.state.json` beside the vault records the newest version saved on this machine. A vault with a lower version stops every command with exit code 1 and a message pointing to `restore`. The version cannot be raised without the data key, because the seal covers it. |
| The vault is damaged or a change must be undone | Before each save the file being replaced is copied to `backups/vault-<version>.json`. The newest five are kept. |

The backups are copies of the vault file: ciphertext, with the same readable attributes (names in format 1), types, update times and visible coordinates. No file the program keeps holds a value in the clear.

```
privfill.py restore              list the backups: label, time saved, item count
privfill.py restore <label>      put that backup back
```

The label of a backup is its version. The format 1 vault kept from before the migration is listed as `<version>-format1`, marked as such, and is not counted among the five. A vault made anew in the same place counts its versions from 1 again, so a rotated backup can share its number with the pinned one; it is then listed as `<version>-regular`, and neither hides the other. A bare version that two backups share means the one that belongs to the current vault; when that cannot be told (the current vault is missing or damaged, or both belong to it), `restore` changes nothing, exits with code 1 and names the two labels to choose from.

A restored backup becomes a new version (higher than any seen), so it is not mistaken for a rollback, and the vault it replaces becomes a backup in turn. Restoring works when the current vault is damaged or missing, using the backup's own unlock entry. It asks for the passphrase.

**Limits.** Rollback detection compares against a record on the same disk: someone who can replace both `vault.json` and `vault.state.json` with older copies is not detected. Deleting `vault.state.json` only switches the check off until the next save. The backups live in the same directory as the vault and protect against damage and mistakes, not against losing the disk: copy a manager export elsewhere for that.

## Exported backups

`privfill.py manage` can export every item to a new file in this same format, with the data key wrapped under a passphrase chosen for the backup (so a backup does not depend on the unlock method or the machine it came from) and import it again. The export refuses to overwrite a file and is written in one step. A backup holds the same things the vault file does, and the same limits apply: attributes, types, update times, visible coordinates and value lengths are readable without its passphrase, and a forgotten backup passphrase cannot be recovered. Importing asks before replacing items that exist.

## Upgrading from the plain-text data file

Versions before the vault kept items in a plain-text file, `~/.privfill/profile.md` (in the earliest versions `个人信息.md`, possibly next to the program, or wherever `PRIVFILL_DATA` pointed). To move it into the vault:

1. Install the new version (`./install.sh`). It says so if it finds an old data file.
2. Run `python3 ~/.privfill/privfill.py migrate` (or `migrate <path>` for a file elsewhere).
3. The program writes every item the vault does not have yet, then reads every item back from the vault file and compares it with the old file. It prints counts only.
4. If an item is already in the vault with a different value, or anything reads back differently, it stops and leaves both the vault's value and the old file untouched. Decide in `privfill.py manage`, then run `migrate` again.
5. If everything matched, it lists files that look like copies of the old one (same content, or the same name with a suffix, in the directories privfill has used), and asks you in a local window whether to delete the old file. Only a yes there deletes it: the file is overwritten with random bytes, flushed and removed.

`migrate` can be run any number of times: items already in the vault with the same value are left alone, and with no old file it says there is nothing to do.

**Limits of deletion.** Overwriting a file does not reliably erase it on journaling or copy-on-write file systems (ext4 with data journaling, btrfs, ZFS) or on SSDs, which write elsewhere and keep old blocks until they reuse them. It does nothing for backups, snapshots, synced folders or a copy in a git repository. Full-disk encryption is what protects data that may remain.

## Dependency

Encryption uses the Python library `cryptography`, installed with the system package manager: `python-cryptography` on Arch, `python3-cryptography` on Debian, Ubuntu and Fedora. Without it, every command that needs a value stops with exit code 1 and a message naming these packages.

## What the vault protects

Someone who obtains the vault file without the passphrase does not learn any value. That covers:

- another program running as you that reads the file,
- an assistant that reads the file against the rules,
- a backup, a synced copy, or the disk of a lost machine.

A changed item is noticed the next time it is used, so a value cannot be silently replaced or exchanged with another. Removing or adding an entry, or putting back an older copy of the vault, is noticed too (see Durability).

## What it does not protect

- **What the file shows without the passphrase**: how many items there are, their attributes, their types, when each was last changed, their visible coordinates, order and preferred marks, the length of each value and of each item's hidden coordinates in bytes, and how many subjects and dimensions there are (but not the aliases of a subject, nor which subject an item belongs to while the subject dimension is hidden).
- **A weak passphrase.** The key derivation makes each guess slow and memory-hungry; it cannot make a short or common passphrase strong.
- **The machine while you use it.** A program running as you can watch the passphrase being typed, replace the privfill program, or read the memory of the running process. Encryption at rest does not help against that.
- **A caller that sets up its own vault.** The test hook `PRIVFILL_PASSPHRASE_TEST` takes the passphrase from the environment, for vaults of fake data. It refuses any vault inside `~/.privfill`, but a caller that ignores the rules could point `PRIVFILL_VAULT` elsewhere and create a vault whose passphrase it knows. The sign is that you were never asked to choose a passphrase.
- **Filled outputs.** They are ordinary files containing your details in plain text.
- **Rollback of both files at once.** Putting back older copies of both `vault.json` and `vault.state.json` is not detected (see Durability).
- **A plain-text data file from an earlier version** until it is migrated (see below), and any copy of it made before.
