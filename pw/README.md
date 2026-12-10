# pw

The one tool both household agents use to read and write a Pantry Wizard sheet. Agents follow [`AGENT_INSTRUCTIONS.md`](../AGENT_INSTRUCTIONS.md) at the repository root; this page is for people working on the tool.

```
pip install -e "pw[sheets]"        # from the repository root
cd pw && PYTHONPATH=src:tests python -m unittest discover -s tests    # no network, about a second
```

| Module | Holds |
| --- | --- |
| `schema.py` | tabs, columns, owners, closed vocabularies |
| `backend.py` | in-memory fake, JSON file, Google Sheets |
| `store.py` | a workbook loaded once and committed once; append and set-by-key |
| `ops.py` | the operations agents send, and the merged list |
| `receipts.py` | receipt ingest, auto-close, photo and official copies of one trip |
| `stats.py` | purchases per item, buying rhythm, the stock word |
| `query.py` | the history reads (`pw purchases`, `trips`, `requests`, `said`, `prices`), `pw context`, `pw sql` and `pw schema`: the workbook as an in-memory SQLite database, with views |
| `brief.py` | trip brief, the confirmed-deal rule, relevance, change detection, trip refresh tier |
| `costco_bridge.py` | snapshot for the importer, applying its mutation file, the lease |
| `migrate.py` | empty workbook, schema 0.3 to 2.x, and `pw upgrade` between 2.x layouts |
| `cli.py` | the `pw` command, `doctor`, the operations log |
| `keep_import.py` | `pw keep-import`: unchecked lines from one Google Keep list |

Try it without Google:

```
pw --file /tmp/book.json init --timezone America/Los_Angeles
pw --file /tmp/book.json apply --by alex '[{"op": "new_item", "name": "Milk", "new_source": true}, {"op": "add", "item": "milk"}]'
pw --file /tmp/book.json list
pw --file /tmp/book.json brief costco
pw --file /tmp/book.json requests --days 7
pw --file /tmp/book.json schema
pw --file /tmp/book.json sql "SELECT name, status FROM requests"
```

## What is and is not tested

- Every operation, the stock word, the deal rule, the brief, receipts and the migration run against an in-memory workbook.
- `tests/test_importer.py` runs the real `costco-sync` from `integrations/costco` through the bridge against a fake Costco, so the two packages cannot drift apart on the snapshot or the mutation file without a test failing.
- `tests/test_sheets_backend.py` drives `SheetsBackend` against a stand-in for the Google client. It checks the ranges and bodies `pw` sends. It is not Google. The first run against a real sheet should be `pw doctor` on a copy.
- `tests/test_keep_import.py` runs `pw keep-import` against a fake Keep and an in-memory sheet. CI does not install `gkeepapi`.

## How a write reaches the sheet

A command reads the tabs it needs in one `values.batchGet`. Changes are held in memory and committed together: one `values.append` per tab that gains rows, one `values.batchUpdate` for every changed cell, and for a replaced tab an update followed by a clear of the rows below it. Adding to the list is one read and one append. Values are written as text, so Sheets never reformats a SKU or a timestamp.

The commit is several calls, not one transaction. If it stops halfway, run the same `pw apply` again with the same `--ref`: operations already recorded are skipped.

Every Sheets HTTP call times out after 10 seconds. When a command sets a deadline, retry sleeps stop at that deadline.

Every invocation appends one line to `~/.pantry-wizard/ops.log` with its duration and the number of Sheets reads and writes.

## Google Keep import

`pw keep-import` copies the unchecked lines of one shared Google Keep list onto the shopping list. It is unofficial: it uses the private Keep API through `gkeepapi`, and it will break if Google changes Keep. Install it with `pip install -e "pw[keep]"`.

Setup, once:

1. Create a dedicated bot Google account and share the Keep list with it as a collaborator.
2. From that account's `oauth_token` cookie, exchange a master token once: `gpsoauth.exchange_token(email, oauth_token, android_id)` (see the gkeepapi docs). The token looks like `aas_et/...`.
3. Store `{"email": "...", "master_token": "..."}` in a JSON file outside the repo, mode `0600`. `pw` refuses a looser mode and never prints the token.
4. Set `PW_KEEP_CREDENTIALS` (that path), `PW_KEEP_LIST` (the note id, or the list's exact title; zero or several title matches is a failure), and `PW_KEEP_BY` (a person already in Sources, such as `eric`). `--credentials`, `--list`, and `--by` override the variables.

Each run logs in, syncs once, and reads the unchecked lines. Checked lines are left as they are. Empty text stays in Keep, and so does anything on more than one line or longer than 80 characters: the tool will not guess what those mean. Anything else is added in one sheet read and one commit. An exact slug match against an item key, name, or alias files the line under that item; otherwise it is a one-off text add, which the list allows. The Keep item id is stored as `ref` (`keep:<id>`). A later run sees that ref and does not add the row again. A Keep item that already landed under its ref is just deleted on a rerun, even if its PW request was closed meanwhile.

If the sheet commit fails, nothing is removed from Keep. After a commit, lines that were added (and lines an earlier run already recorded, whose Keep delete did not land) are deleted with `item.delete()` and one more sync. If that sync fails, the command says `imported, Keep cleanup failed, next run will retry safely` and exits. The ref is what makes the retry safe.

`--dry-run` reads Keep, validates with `pw apply --check`, and writes and deletes nothing. `--json` prints the same result as JSON. `--deadline` (default 45 seconds) aborts the run. A deadline before the sheet commit deletes nothing. A deadline after the commit exits 3 with the cleanup message; the ref makes the next run safe.

Exit codes: `0` imported and deleted, `4` nothing unchecked, `3` partial (something stayed in Keep, the Keep cleanup failed, or the deadline fired after the commit), `1` failure (login, list, sheet, or a deadline before the commit). Argparse errors stay `2`.
