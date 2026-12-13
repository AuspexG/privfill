# A format 1 vault

Written by privfill itself at commit 1ee9076, the last version before vault format 2, so that the
migration is tested against a file the old code really produced. Fake data only:

- `old-vault.json`: the vault (not named `vault.json`, which `.gitignore` keeps out of the repository), with a passphrase and a keyring unlock entry, eight items (one per item type) and one raised sensitivity level. scrypt is set cheap (`n` = 1024).
- `keyring.json`: the fake keyring service's file (`PRIVFILL_KEYRING_TEST`), holding the made-up keyring secret of this vault.
- `values.json`: the made-up passphrase and values, and a grant tag made with the vault's key before format 2.

Tests copy these files into a temporary directory before using them; they are never changed in place.
