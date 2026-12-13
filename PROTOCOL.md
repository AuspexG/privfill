# privfill protocol, version 1

This is the contract between privfill and the AI tool that calls it (the "caller"). It defines how personal details are entered, how they are used, and what the program reports back.

One principle runs through all of it: **values stay on the machine**. No command the caller sends and no output it receives contains the value of a personal detail, only item names.

## 1. Terms

| Term | Meaning |
|---|---|
| Item | One personal detail: a name and a value, for example the item named `date of birth`. |
| Vault | The local encrypted file holding all items (format in `docs/vault.md`). The caller must not read, edit or list it. |
| Entry protocol | The JSON the caller passes to `form`, describing the questions to ask the person. |
| Placeholder | A marker in a document that stands for an item, written `{{item name}}`. |
| Master | A document with placeholders and no real values. The caller works only on masters. |
| Output | A copy of a master with the real values filled in. The caller must not read it. |

## 2. Entry protocol

### 2.1 Structure

```json
{
  "protocol": 1,
  "title": "Form title",
  "note": "One or two sentences for the person",
  "fields": [
    { "name": "date of birth", "type": "date", "hint": "e.g. 2005-03-04" }
  ]
}
```

Top-level keys:

| Key | Required | Type | Meaning |
|---|---|---|---|
| `protocol` | no | integer | Protocol version. Treated as 1 when absent; anything else is rejected. |
| `title` | no | string | Form title. |
| `note` | no | string | Why the details are needed and where they will be used. |
| `fields` | yes | array | At least one field. |

Field keys:

| Key | Required | Type | Meaning |
|---|---|---|---|
| `name` | yes | string | Item name, and the name used in placeholders. Not empty; no `\|`, `{`, `}` or newline; not `Item` or `项目`. Unique within the form. |
| `label` | no | string | The question shown on the form. Defaults to `name`. |
| `hint` | no | string | How to fill it in. Text after "e.g." (or "例如") is shown as the grey example inside the input box. |
| `type` | no | string | See 2.2. Defaults to `text`. |
| `required` | no | boolean | Defaults to `false`. When false, an empty answer means skip. |
| `section` | no | string | Starts a new group before this field; the value is the group title. |
| `choices` | for `choice` | array of strings | The options. Not allowed on other types. |
| `pattern` | no | string | A regular expression the normalized value must fully match. |
| `pattern_hint` | no | string | Shown to the person when `pattern` does not match. |
| `sensitivity` | no | string | `low`, `medium` or `high` (section 2.4). Raises the item's stored level; never lowers it. |

**The protocol holds questions, never answers.** Any key not listed above, including `value`, `default` and `answer`, makes the program reject the whole protocol with exit code 4.

### 2.2 Types and normalization

The person may type in whatever way is natural; the program normalizes locally by fixed rules. The rules are pattern-based, not language understanding, so an answer such as "last spring" is not accepted for a date and the form asks for a rewrite.

| `type` | Accepted | Stored as | Check |
|---|---|---|---|
| `text` | any single line | runs of whitespace collapsed to one space | none |
| `date` | `2005-3-4`, `2005/03/04`, `2005.3.4`, `2005年3月4日`, `20050304` | `2005-03-04` | must be a real date |
| `phone` | `138 0013 8000`, `+86 138-0013-8000` | `13800138000` | 7 to 15 digits after removing spaces, dashes, brackets and a leading +86 |
| `id_card` | 18-character PRC resident ID, spaces and lower-case x allowed | no spaces, upper-case X | 18 characters and a correct check digit |
| `email` | an email address | trimmed | shaped like `a@b.c` |
| `number` | digits, with commas or full-width digits | plain number | integer or decimal |
| `choice` | picked from a list | the chosen option | must be one of `choices` |

Date parsing reads year, month, day in that order. All types except `text` first convert full-width characters to half-width. A `|` in a value is stored as the full-width `｜`.

### 2.3 Form behaviour

- Items already in the vault are pre-filled. They appear only on the person's screen.
- An item the person changes counts as updated; one left alone counts as unchanged; an empty optional field counts as skipped.
- If a check fails, the form stays open and states the reason under the field.
- If the person cancels or closes the window, nothing is saved and the exit code is 3.
- The form's own text is in English or Chinese, following the system locale or `PRIVFILL_LANG`. `title`, `note`, `label`, `hint` and `section` are shown as the caller wrote them.

### 2.4 Sensitivity

Every item has a level. Without `sensitivity` in the protocol it follows the type: `id_card` is `high`; `phone`, `date` and `email` are `medium`; the rest are `low`. The protocol can raise a stored level but never lower it; a lower level is ignored, so the caller cannot make an item less protected. The level is stored in the vault and covered by its seal.

| Level | Effect |
|---|---|
| `low`, `medium` | Used without asking. |
| `high` | `render`, `fill` and `pack` find, before reading any value, which items they would use. If one is `high`, the person is asked in a local window that names the masters, the output and every item used: **Allow once**, **Allow for 10 minutes**, or **Don't allow**. |

"Allow for 10 minutes" covers the same command with the same master content and the same high items; a changed master asks again. The grant is stored beside the vault with a tag made with the vault's data key, so it cannot be written without unlocking the vault. "Don't allow" ends the command with exit code 7, and nothing is written. The answer can only be given in the window: no argument, environment variable or tool input answers it for a vault the caller cannot unlock itself (the test hook `PRIVFILL_CONFIRM_TEST` refuses any vault inside `~/.privfill` and turns the keyring off).

## 3. Placeholders

### 3.1 Syntax

```
{{item name}}
{{item name|step}}
{{item name|step|step|...}}
```

Whitespace just inside the braces and around each `|` is ignored. The name must match an item exactly. If it does not exist the command fails with exit code 2 and lists the available names; nothing is left blank or guessed.

A step is a format (3.2) or a derivation (3.3). Steps run left to right, each on the result of the one before: `{{身份证号|生日|年月日}}` takes the birthday out of the ID number, then writes it as `2005年3月4日`. An empty step changes nothing.

### 3.2 Formats

| Format | Applies to | Example for `2005-03-04` or `13800138000` |
|---|---|---|
| a template using `YYYY`, `MM`, `DD`, `M`, `D` | `date` | `YYYY/MM/DD` gives `2005/03/04`; `YYYYMMDD` gives `20050304`; `D.M.YYYY` gives `4.3.2005` |
| `年月日` | `date` | `2005年3月4日` |
| `firstN` (or `前N位`) | any | `first3` gives `138` |
| `lastN` (or `后N位`) | any | `last4` gives `8000` |

A format that does not apply to what it receives fails with exit code 2.

### 3.3 Derived values

Some details are held in another item. A derivation computes such a detail when filling, keeps it in memory for that one run and never stores it.

| Step | Applies to | Result |
|---|---|---|
| `生日` or `birthday` | `id_card` | the birthday held in characters 7 to 14, as a date (`2005-03-04`), so any date format may follow |
| `性别` or `sex` | `id_card` | the sex held in the 17th digit: odd `男`, even `女` for `性别`; `male`, `female` for `sex` |

English step names ignore case. A derivation must be the first step. On an item of another type, or on an ID number whose embedded date is not a real date, it fails with exit code 2 and nothing is written.

A derived value has the sensitivity of the item it comes from: `{{身份证号|性别}}` asks for the same local confirmation (2.4) as `{{身份证号}}`, and the window names the ID number item.

The report names the source of every derived use, never the value: `Filled 性别 x1 (derived from 身份证号)`. In `--json` results a derived use is counted under `source|step`, for example `{"身份证号|性别": 1}`; no item name contains `|`, so the two kinds of key cannot be confused.

### 3.4 Where substitution happens

| File | Handling |
|---|---|
| `.docx`, `.xlsx`, `.pptx` | Placeholders are found in the visible text of each paragraph (Word, including headers, footers and text boxes), each cell string or comment (Excel) and each text paragraph (PowerPoint), so a placeholder may be split over several text runs; the value takes the formatting of the run where the placeholder begins. A placeholder never spans two paragraphs. Elsewhere in the `.xml` and `.rels` parts (link targets, document properties) placeholders are substituted as plain text. Values are XML-escaped, and characters that XML cannot carry at all (most control characters) are left out; images and other binary parts, and parts without placeholders, are untouched. |
| `.ipynb`, `.json` | Parsed, every string substituted, written back. |
| `.pdf` | Placeholders are filled in the values of form fields (`/V`, and the default `/DV`); text printed on the page is not touched. A filled field loses its old appearance and the form is marked `NeedAppearances`, so the PDF reader draws the value in a font that has its characters; a reader that ignores the flag shows that field empty until it is clicked. An encrypted PDF is refused. Needs the `pypdf` library (`python-pypdf` on Arch); without it a PDF fails with a message saying so, and nothing else is affected. A PDF without placeholders in its fields is copied unchanged. |
| anything else | Substituted as UTF-8 text. A file that is not UTF-8 (an image, an archive) is copied unchanged, so `render` can still give it a name; one that is not UTF-8 but seems to hold a placeholder is refused rather than copied unfilled. |
| file names | The output path of `render` and every path given to `pack` may contain placeholders. |

## 4. Commands

No command prints a value. `privfill` stands for however the program is invoked, for example `python3 ~/.privfill/privfill.py`.

| Command | Effect |
|---|---|
| `privfill init` | Create an empty vault (mode 600); the person chooses its passphrase in a local dialog. No-op if it exists. |
| `privfill keys` | List the stored item names. |
| `privfill protocol` | Print a summary of the entry protocol. |
| `privfill form '<JSON>'` or `form <file>` | Show a form described by an entry protocol. |
| `privfill add <item>` | Enter one required `text` item. |
| `privfill render <master> <output>` | Copy the master to the output path and fill it; the master stays untouched. |
| `privfill fill <file>...` | Fill in place. This destroys the master, so use it only on throwaway copies. |
| `privfill pack <archive> <file>...` | Bundle the files into a zip archive at the archive path, each under its base name. Every path may contain placeholders, so outputs can be named without knowing a value. The files are only read. The archive appears complete or not at all; an archive already at that path is replaced, and a new one is created with mode 600. Directories, and two files with the same base name, are refused with exit code 1. |
| `privfill manage` | Open the local manager window (for the person, not the caller). Prints nothing. |
| `privfill mcp` | Serve `keys`, `form`, `render` and `pack` as Model Context Protocol tools on standard input and output (see `docs/claude-code.md`). Each tool returns its command's `--json` object, with `isError` true when `code` is not 0. No tool takes or returns a value. |
| `privfill unlock [add\|change\|remove keyring\|passphrase]` | Without arguments, list the unlock methods the vault has and whether a desktop keyring is reachable. With them, add, change or remove a method; the data key is rewrapped and no item is re-encrypted. The last method cannot be removed. See `docs/vault.md`. |
| `privfill audit [--min-length N] [--window] <path>...` | Look for stored values, in the forms they take in the wild, in the files under the paths and in their names. Prints item names, counts and numbered locations, never a value or a path; `--window` shows the person the paths in a local window. Exit code 6 if anything was found, 0 if not. Values shorter than N characters (default 4) are not searched. See `docs/audit.md`. |
| `privfill audit --transcripts [<directory>]` | The same over an assistant's session transcripts (`.jsonl`, default `~/.claude/projects`), reported by session number. |
| `privfill precommit install\|remove [<repository>]` | Install or remove a git pre-commit check that stops a commit whose staged files or file names hold a stored value. See `docs/audit.md`. |
| `privfill migrate [<old data file>]` | Move the plain-text data file of an earlier version into the vault and verify every item locally; prints counts only. Stops, with exit code 1 and the old file untouched, if an item differs. Deleting the old file is offered in a local dialog. See `docs/vault.md`. |
| `privfill restore [<version>]` | Without a version, list the vault's backups (version, time saved, item count). With one, put that backup back as a new version; the vault it replaces is kept as a backup. See `docs/vault.md`. |
| `privfill verify` | Check the activity log (section 8). Exit code 0 if intact, 1 if a record was edited, deleted or reordered. Appends nothing. |

Every file that `render`, `fill` or `pack` fills or writes is recorded, by path and content hash, in a registry inside the vault's directory. The caller must not read it. If the record cannot be made, `render` and `pack` write nothing and exit with code 1, and `fill` reports the file as failed.

`privfill guard` is not for the caller. It is run by the caller's tool before each tool call, with the call as JSON on standard input, and answers through its exit code alone: 0 allows the call, 2 denies it, with a one-line reason on standard error that never contains a path or a value. It denies calls that would read, change, list or search the vault's directory or a recorded output, and allows the commands in the table above and the program's own MCP tools. The input format and the decisions are in `docs/guard.md`.

### 4.1 Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Usage or runtime error |
| 2 | A placeholder names an item that does not exist, or a format or derivation does not apply |
| 3 | The person cancelled the form |
| 4 | The entry protocol is invalid |
| 5 | The vault was not unlocked: the person entered a wrong passphrase, or the keyring holds no key for it |
| 6 | `audit` found at least one stored value |
| 7 | The person declined the use of a high-sensitivity item; nothing was written. Do not retry unless the person asks. |

Every command that reads or writes a value (`form`, `add`, `render`, `fill`, `pack`) unlocks the vault: through the desktop keyring if the vault has that method and the keyring holds its entry, otherwise by asking the person for the vault passphrase in a local dialog; `keys` does not unlock. The caller never supplies the passphrase or the keyring secret. A line starting with `Note:` tells the person something about how the vault was set up (for example that no keyring was reachable). If the person closes the dialog the exit code is 3; after exit code 5, ask the person before trying again. A vault that is unreadable or was altered, and a missing encryption library, give exit code 1 with a message that says which.

If the activity log cannot be written after a command has done its work, the command reports that and exits with 1 (unless it already failed); its effect is not undone.

Placeholders are filled only inside the program, which never passes a value to another program, so no value is ever placed on a command line. There is no command that runs a program with placeholders in its arguments; use `render` for naming and `pack` for bundling.

### 4.2 JSON output

With `--json` before the subcommand, the output is one JSON object:

```json
{ "ok": true, "code": 0, "message": "human-readable text", "...": "fields per command" }
```

| Command | Extra fields |
|---|---|
| `keys` | `items`: array of item names |
| `form`, `add` | `items`: one entry per field with `name`, `status`, `type`, `placeholder`, `stored` |
| `fill` | `files`: one entry per file with `index`, `ok`, `used` |
| `render` | `used`: `{item name: count}`; a derived use is counted under `source\|step` (3.3) |
| `pack` | `packed`: the number of files in the archive; `used`: `{item name: count}`, derived uses as for `render` |
| `init` | `created` |
| `verify` | `intact`, `records` |
| `unlock` | `methods`: the enrolled methods; `keyring_available` when listing |
| `render`, `fill`, `pack` after a decline | `declined`: the high-sensitivity item names |
| `audit` | `found`: `{item name: count}`; `locations`: a list of `{index, items}`; `scanned`, `skipped` (counts); `too_short` (item names) |
| `precommit` | `status`: `installed`, `updated`, `chained`, `removed`, `restored` or `absent` |
| `migrate` | `found`; then `total`, `added`, `present` (counts), `conflicts` (item names), `mismatched` (count), `copies` (paths), `deleted` |
| `restore` | `backups`: a list of `{version, saved, items}`; or `restored`: the item count |

`status` is one of `created`, `updated`, `unchanged`, `skipped`. `stored` says whether the item now exists in the vault.

`fill` and `pack` refer to files by index, not by name, because a file name may itself contain personal details.

### 4.3 Environment

| Variable | Meaning |
|---|---|
| `PRIVFILL_VAULT` | Path of the vault. Default: `~/.privfill/vault.json`. |
| `PRIVFILL_LANG` | `en` or `zh` for the form text. Default: from the system locale. |

Command output is always English, since it is read by the caller.

## 5. Rules for the caller

1. Do not read, edit or list the vault or its directory.
2. Do not ask for values in conversation, and do not put values in a protocol or on a command line.
3. Write, review and revise only masters. To change an output, change the master and render again.
4. After rendering, do not read, compare or list the output or its directory. Judge the result by the reported counts and exit code, and leave the final check to the person.
5. Keep masters and outputs in different directories.
6. When an item is missing, ask the person with `form`. Do not invent a value or leave a blank.
7. Do not write values to memory or notes, and do not send them to any external service.

## 6. What this does and does not guarantee

It guarantees that, as long as the caller follows section 5, values do not appear in anything the caller sends or receives.

It does not guarantee:

- That the caller follows the rules. The program is not a sandbox: a caller that can read files can read an output, and can see the item names in the vault. Combine it with the caller's own permission system (see `docs/claude-code.md`) so that every access needs the person's approval. The `guard` command (`docs/guard.md`) lets that system refuse calls that name the vault's directory or an output; it judges what a call says and cannot stop a caller that hides what it does.
- Anything about details the person types into the conversation. Those have already been sent.
- Where outputs go. Outputs are plain text.
- More than encryption at rest. The vault keeps values from anyone who reads the file without the passphrase. It does not hide item names, and it does not protect against a program that runs as the person while the vault is in use. The boundary is set out in `docs/vault.md`.

### 6.1 The process

At startup the program disables core dumps and, on Linux, marks itself non-dumpable, so that another process of the same user cannot attach a debugger to it or read its memory through `/proc`. Root still can.

| Platform | Core dumps | Non-dumpable |
|---|---|---|
| Linux | disabled | yes |
| macOS and other POSIX systems | disabled | not available; skipped |
| Windows | not available; skipped | not available; skipped |

A step that is unavailable or refused is skipped without a message and the command runs as usual: these are extra barriers, and the guarantee about output does not depend on them.

### 6.2 Output on failure

No value appears in standard output, standard error or the JSON object, on failures as on success:

- Files are referred to by index, never by name.
- The program's own messages (an invalid protocol, an answer the form refused, a file that cannot be packed) are fixed texts that quote only what the caller wrote in the protocol.
- A missing item or an unusable format is reported with the text of the placeholder, unless that text resembles a stored value, as it does when an output is filled a second time. It is then replaced by `(not shown: it may hold a value)`.
- Any other error, expected or not, is reported by its type and never by its message; one the program did not expect reads `Failed: unexpected error (<type>)`, exit code 1. A vault that is damaged or will not unlock is reported by a fixed text. An interrupt (Ctrl-C) ends the command the same way, with no traceback.

## 7. Versioning

The protocol version is an integer. Adding optional keys or new types does not change it; changing the meaning of an existing key or removing one does. The program rejects versions it does not support.

## 8. Activity log

Every command that changes something appends one record to `activity.log` in the same protected directory as the data file: `form` and `add` (item names with `created`, `updated` or `unchanged`), `render` and `pack` (item names with the number of times each was used, in the file content and in the paths; a derived use under `source|step`, section 3.3), and `fill` (one record per file actually filled). A command that fails appends nothing, except that `fill` still records the files it did fill before a later file failed. Reading commands (`keys`, `protocol`, `verify`, `init`) append nothing.

A record is one JSON line: `seq`, `time` (UTC), `command`, `items`, `master` (SHA-256 of the master's content before filling, or null), `prev` (hash of the previous record) and `hash`. It holds no value and no path, and files are never named. `privfill verify` recomputes the chain, so an edited, deleted or reordered record is reported by its position.

Growth is bounded. A log file that reaches 1 MiB becomes `activity.log.1`, the earlier ones shift up, and only five files are kept (about 5 MiB); the oldest records are then dropped. The chain runs across the files and verification starts from the oldest record still kept. `activity.log.lock` is an empty file used so that two commands at once cannot fork the chain.

It does not detect removal of the newest records, or of everything, since the chain has no outside anchor; and anyone who can write to the directory can rewrite the whole chain. Run `privfill verify` and keep a note of the record count if that matters.
