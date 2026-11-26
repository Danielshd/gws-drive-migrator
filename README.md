# gws-drive-migrator

[![CI](https://github.com/Danielshd/gws-drive-migrator/actions/workflows/ci.yml/badge.svg)](https://github.com/Danielshd/gws-drive-migrator/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![License](https://img.shields.io/badge/license-MIT-green)

A command-line tool that **safely moves a Google Workspace shared drive into a folder of another shared drive** (for example, into an `Archive` drive). It keeps everyone's access, checks that nothing was lost, and deletes the old drive only after a verification gate passes and you type the drive's exact name.

```bash
drive-migrate --source 0ASOURCE... --dest-parent 0AARCHIVE... \
              --admin admin@company.com --credentials sa.json            # dry run
drive-migrate ... --execute                                               # migrate + verify
drive-migrate ... --execute --delete-source                               # + delete the empty source
drive-migrate ... --execute --resume                                      # continue an interrupted run
```

## Why I built it

Companies collect shared drives: one per team, per project, per acquisition. Consolidating them by hand in the Admin console is slow and risky: hundreds of folders, members with different roles, external collaborators, and no record of what was done.

I led a consolidation of about a hundred shared drives in a 1,000+ user Workspace. The procedure that worked was always the same: **read everything first, change one thing at a time, verify before anything destructive, and keep an audit trail**. One lesson came from a mistake: re-running a "create" command that looked like it had failed produced a duplicate drive. So this tool never retries a create and refuses to make a second destination folder.

This repository is that procedure as a clean, tested tool anyone can run.

## How it works

```mermaid
flowchart TD
    A["Phase 0: identity<br/>source drive + destination folder exist"] --> B["Phase 1: inventory (read-only)<br/>items, total count, members, trashed"]
    B --> C{"--execute?"}
    C -- no --> D["Dry run: print the plan,<br/>write plan.json, stop"]
    C -- yes --> E["Phase 2: create ONE destination folder<br/>(or reuse it with --resume)"]
    E --> G["Phase 3: grant every member on the empty folder<br/>(no notification emails)"]
    G --> F["Phase 4: move top-level items, one at a time<br/>a failed move is logged, not fatal; retry once"]
    F --> H{"Phase 5: verification gate<br/>5 checks: items, counts, members"}
    H -- fail --> I["Stop. Source is NOT deleted.<br/>Everything is still reversible."]
    H -- pass --> J{"--delete-source and<br/>typed name matches?"}
    J -- yes --> K["Phase 6: delete the empty source drive"]
    J -- no --> L["Done, source kept"]
```

**Access comes before content.** Members are granted on the new folder while it is still empty, so if a run stops half-way (for example the destination drive is full), nobody loses access to the files that already moved.

**Moving only the top-level items** is enough: everything inside a folder moves with it. That keeps the number of API calls small and the log readable.

**Interrupted runs are continued, never duplicated.** If a folder with the drive's name already exists in the destination, `--execute` refuses to create another one (the dry run warns about it too). `--resume` continues in that folder: it moves what is left, adds only missing permissions and runs the verification gate again.

### Who gets access

Every member of the source drive is re-granted on the new folder **at the same role**, with these documented exceptions:

| Case | What happens | Why |
| --- | --- | --- |
| Role `organizer` (Manager) | becomes `fileOrganizer` (Content manager) | Folders cannot have the shared-drive-only Manager role; Content manager is the closest. |
| Deleted account | skipped | There is nobody to give access to. |
| `--skip-member EMAIL` | skipped, then **checked** | People who already have access through the destination drive (for example the archive's managers). The verification gate fails if they don't really have that access. |

### The verification gate

After the move, five checks must pass before deletion is even possible:

| Check | Passes when |
| --- | --- |
| Source drive is empty | 0 non-trashed items left in the source |
| Every planned item is in the new folder | each top-level item from the plan is now a child of the new folder (by ID) |
| Item count matches | recursive item count in the new folder = count taken in Phase 1 |
| Every member has access | each re-granted member has at least the planned role on the new folder |
| Skipped members have access | each `--skip-member` really has that role through the destination |

As a last safety net, Google itself refuses to delete a shared drive that still contains files, and the tool never asks it to delete them.

Right before deleting, the tool checks once more that no new file appeared in the source while you were typing the name.

## Example

Dry run (nothing is changed):

```text
Source:        Finance Team (0ASOURCEDRIVE01)
Destination:   new folder 'Finance Team' in 0AARCHIVEDRIVE1
Top-level:     2 items to move (4 items in total)
Trashed:       1 (left behind)
Members:       4 to re-grant, 3 skipped
   + lead@example.com: organizer -> fileOrganizer
   + dana@example.com: writer -> writer
   + finance@example.com: reader -> reader
   + example.com: commenter -> commenter
   - gone@example.com: deleted account
   - it-lead@example.com: already has access through the destination
   - admin@example.com: already has access through the destination
DRY RUN: nothing was changed. Re-run with --execute to migrate.
```

With `--execute --delete-source`:

```text
  folder_created: folder=1AbC..., name=Finance Team
  granted: folder=1AbC..., member=lead@example.com, role=fileOrganizer
  granted: folder=1AbC..., member=dana@example.com, role=writer
  granted: folder=1AbC..., member=finance@example.com, role=reader
  granted: folder=1AbC..., member=example.com, role=commenter
  moved: item=1XyZ..., name=2024
  moved: item=1QwE..., name=README.pdf
  verified: passed=True
Verification:
  [PASS] Source drive is empty: expected 0, found 0
  [PASS] Every planned item is in the new folder: expected 2, found 2
  [PASS] Item count matches (including subfolders): expected 4, found 4
  [PASS] Every member has access: expected 4, found 4
  [PASS] Skipped members have access through the destination: expected 2, found 2
Type the source drive name "Finance Team" to delete it: Finance Team
  source_deleted: drive=0ASOURCEDRIVE01, name=Finance Team
Source drive deleted (a Workspace admin can restore it for a limited time).
```

Every run writes an audit folder `runs/<timestamp>-<drive-id>/`:

| File | Contents |
| --- | --- |
| `plan.json` | the full plan: items, counts, grants, skipped members |
| `source-members.csv` | the source drive's members before the change |
| `source-items.csv` | the top-level items that were moved |
| `actions.jsonl` | one line per change, with a timestamp |
| `verify.json` | the result of each verification check |

## Safety by design

- **Dry run by default.** `--execute` is required to change anything, and `--delete-source` only works together with `--execute`.
- **One change at a time**, each recorded in `actions.jsonl` before moving on. A failed move or grant is recorded and the run continues; the gate then fails, so nothing is deleted.
- **No duplicates:** the tool stops if a folder with the same name already exists in the destination (use `--resume` to continue in it), and the "create folder" call is never retried automatically.
- **Double-gated delete:** verification must pass *and* you must type the exact drive name. Until then you can undo everything by moving items back. After deletion, a Workspace admin can still restore the drive for a limited time.
- **No email storm:** permissions are added with `sendNotificationEmail=False`.
- **Temporary access is explicit:** Google only lets shared-drive members list files, and only Managers can move them out. If the admin is not a member, the tool stops, unless you pass `--allow-temp-access`, which adds the admin as Manager and removes it at the end (also after a dry run or an error). If that removal itself fails, the tool prints a loud warning with the permission ID instead of crashing.
- **Query-injection safe:** Drive IDs are validated before they are placed in a search query.
- **Batch mode stops at the first problem**, so one bad drive never cascades into the next. Malformed batch lines are rejected up front with their line number.

## Tech stack and why

| Technology | Why I chose it |
| --- | --- |
| **Python 3.11+** | Readable for admins; dataclasses make the plan and verification easy to inspect and save as JSON. |
| **google-api-python-client** | Google's official client for the Drive API v3. `execute(num_retries=5)` gives exponential backoff on 429/5xx for free. |
| **google-auth (service account + domain-wide delegation)** | Lets an automated tool act as a Workspace admin without a person signing in, and use `useDomainAdminAccess` to manage drives the admin is not a member of. |
| **argparse** (standard library) | Clear flags with built-in `--help`; no extra dependencies. |
| **pytest + an in-memory fake Drive** | The fake implements the same methods as the real wrapper, so tests can say "this item did not move the first time" or "this permission failed" and check the tool's reaction. Faster and clearer than mocking HTTP. |
| **ruff** | Lint and format, including bandit-style security rules. |
| **GitHub Actions** | Lint and tests on Python 3.11, 3.12 and 3.13. |

The design splits **`drive.py`** (every Google API detail: shared-drive flags, paging, retries) from **`migrator.py`** (the procedure). The procedure reads like the runbook it came from, and it is tested against the fake.

## Setup

1. **Google Cloud:** create a project, enable the **Google Drive API**, create a **service account** and a JSON key.
2. **Admin console:** *Security → Access and data control → API controls → Domain-wide delegation*: add the service account's client ID with the scope `https://www.googleapis.com/auth/drive`.
3. **Admin account:** use a Workspace admin with the *Drive and Docs* admin privilege (`--admin`). It must have access to the destination folder.
4. Install:

```bash
git clone https://github.com/Danielshd/gws-drive-migrator.git
cd gws-drive-migrator
python -m venv .venv && source .venv/bin/activate
pip install .
```

> A domain-wide delegation key can read and change every user's Drive. Keep it out of git, store it in a secret manager, and delete the key when the migration project ends.

## Usage

```text
drive-migrate (--source ID --dest-parent ID | --batch FILE)
              --admin EMAIL --credentials FILE
              [--skip-member EMAIL ...] [--allow-temp-access]
              [--execute] [--resume] [--delete-source] [--runs-dir DIR]
```

Batch file, one drive per line (stops at the first failure):

```text
# source drive          destination folder
0AFinanceDriveId0000    0AArchiveDriveId0000
0AMarketingDriveId00    0AArchiveDriveId0000
```

## Run the tests

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest -q
```

The tests cover: the dry run changes nothing, role mapping and skipped members, temporary access removal (and a failed removal), duplicate-folder refusal, a move that fails half-way (access kept, delete blocked) followed by `--resume`, the retry of an item that did not move, verification failing on missing items, failed grants or skipped members without access, the typed-name delete gate, the re-check before delete, batch-file validation, and the exact arguments of the destructive API calls.

## Project structure

```
drive_migrator/
├── cli.py        # flags, dry run / execute / delete flow, batch mode
├── migrator.py   # the phased procedure and the verification gate
└── drive.py      # Drive API v3 wrapper (shared-drive flags, paging, retries)
tests/
├── fake_drive.py # in-memory Drive used by the tests
├── test_migrator.py
└── test_cli_and_drive.py
```

## Limitations and next steps

- Migrates a whole shared drive into one folder; merging two folders together is not supported.
- Direct shares on individual files are left as they are; a next step is to record them in the inventory for audit.
- Google's own shared-drive limits still apply (for example item count per drive and folder depth).
- The item-count check compares two counts the tool takes itself; the per-item ID check and Google's refusal to delete non-empty drives back it up.
- Next: a `--rollback` command that reads `actions.jsonl` and moves items back.

## License

[MIT](LICENSE)
