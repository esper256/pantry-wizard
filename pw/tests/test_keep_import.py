"""pw keep-import against a fake Keep and an in-memory sheet. No gkeepapi, no network."""

import argparse
import io
import json
import os
import signal
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from helpers import book, household, rows, say
from pantry_wizard import cli, keep_import
from pantry_wizard.errors import PwError

TOKEN = "aas_et/DO-NOT-LEAK-9f3c"


class Item:
    def __init__(self, id, text, checked=False):
        self.id = id
        self.text = text
        self.checked = checked
        self.deleted = False

    def delete(self):
        self.deleted = True


class GList:
    def __init__(self, id, title, items):
        self.id = id
        self.title = title
        self.items = items

    @property
    def unchecked(self):
        return [i for i in self.items if not i.checked and not i.deleted]


class FakeKeep:
    def __init__(self, lists, fail_syncs=0, alarm=False, alarm_sync=False):
        self.lists = list(lists)
        self.syncs = 0
        self.fail_syncs = fail_syncs
        self.alarm = alarm
        self.alarm_sync = alarm_sync

    def get(self, node_id):
        if self.alarm:
            os.kill(os.getpid(), signal.SIGALRM)
        for lst in self.lists:
            if lst.id == node_id:
                return lst
        return None

    def all(self):
        return list(self.lists)

    def sync(self):
        self.syncs += 1
        if self.alarm_sync:
            os.kill(os.getpid(), signal.SIGALRM)
        if self.fail_syncs:
            self.fail_syncs -= 1
            for lst in self.lists:
                for item in lst.items:
                    item.deleted = False
            raise RuntimeError("keep down")
        for lst in self.lists:
            lst.items = [i for i in lst.items if not i.deleted]


class KeepImportTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self._old = {k: os.environ.get(k) for k in ("HOME", "PW_KEEP_CREDENTIALS", "PW_KEEP_LIST", "PW_KEEP_BY", "PW_SHEET")}
        os.environ["HOME"] = self.home
        for key in ("PW_KEEP_CREDENTIALS", "PW_KEEP_LIST", "PW_KEEP_BY", "PW_SHEET"):
            os.environ.pop(key, None)
        self.be = household()
        self.be.read_calls = self.be.write_calls = 0
        self.addCleanup(self._restore_env)
        self.addCleanup(lambda: signal.alarm(0))

    def _restore_env(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def wb(self):
        return book(self.be)

    def go(self, keep, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = keep_import.import_list(
                keep, spec=kw.get("spec", "Shop"), by=kw.get("by", "alex"), workbook=self.wb,
                dry_run=kw.get("dry_run", False), as_json=kw.get("as_json", False))
        return code, buf.getvalue()

    def creds(self, mode, token=TOKEN):
        path = os.path.join(self.home, "keep.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"email": "bot@example.com", "master_token": token}, handle)
        os.chmod(path, mode)
        return path

    def args(self, path, **over):
        values = dict(credentials=path, keep_list="Shop", by="alex", deadline=45, json=False,
                      dry_run=False, file=None, sheet=None, agent="test-bot", exit_code=None, started=0)
        values.update(over)
        return argparse.Namespace(**values)

    def test_import_does_not_load_gkeepapi(self):
        self.assertNotIn("gkeepapi", sys.modules)

    def test_nothing_to_do_does_not_read_the_sheet(self):
        checked = Item("1", "milk", checked=True)
        keep = FakeKeep([GList("list-1", "Shop", [checked])])
        code, out = self.go(keep, spec="list-1")
        self.assertEqual((code, out.strip(), self.be.read_calls, self.be.write_calls, keep.syncs),
                         (4, "nothing to import", 0, 0, 0))
        self.assertFalse(checked.deleted)

    def test_alias_match_and_one_off(self):
        say(self.be, [{"op": "set_item", "item": "eggs", "aliases": "large eggs"}])
        self.be.read_calls = self.be.write_calls = 0
        eggs, candles, done, chore = (Item("1", "Large Eggs"), Item("2", "birthday candles"),
                                      Item("3", "already bought", checked=True), Item("4", "paint the fence"))
        keep = FakeKeep([GList("shop", "Shop", [eggs, candles, done]), GList("chores", "Chores", [chore])])
        code, out = self.go(keep)
        self.assertEqual(code, 0, out)
        self.assertEqual(out.strip(), "added: Large Eggs (eggs item), birthday candles; keep cleanup: ok")
        self.assertEqual(self.be.read_calls, 1)
        self.assertEqual(self.be.write_calls, 1)
        self.assertEqual(keep.syncs, 1)
        got = {(r["text"], r["item"], r["ref"], r["raw"], r["by"]) for r in rows(self.be, "List")}
        self.assertEqual(got, {
            ("Large Eggs", "eggs", "keep:1", "Large Eggs (Google Keep)", "alex"),
            ("birthday candles", "", "keep:2", "birthday candles (Google Keep)", "alex"),
        })
        self.assertTrue(eggs.deleted and candles.deleted)
        self.assertFalse(done.deleted or chore.deleted)
        self.assertEqual([i.text for i in keep.lists[0].items], ["already bought"])

    def test_empty_and_multiline_and_long_text_stay(self):
        blank, note, long, ok = (Item("1", "   "), Item("2", "call mom\nabout Saturday"),
                                 Item("3", "z" * 81), Item("4", "y" * 80))
        keep = FakeKeep([GList("shop", "Shop", [blank, note, long, ok])])
        code, out = self.go(keep)
        self.assertEqual(code, 3, out)
        self.assertIn('"" (empty)', out)
        self.assertIn('"call mom about Saturday" (not understood)', out)
        self.assertIn("z" * 40 + "…", out)
        self.assertNotIn("z" * 81, out)
        self.assertEqual(out.count("not understood"), 2)
        self.assertEqual([(r["text"], r["item"]) for r in rows(self.be, "List")], [("y" * 80, "")])
        self.assertTrue(ok.deleted)
        self.assertFalse(blank.deleted or note.deleted or long.deleted)
        self.assertEqual(self.be.read_calls, 1)

    def test_a_failed_sheet_commit_deletes_nothing(self):
        def boom(appends, cells, replaces):
            raise RuntimeError("sheets down")
        self.be.commit = boom
        item = Item("1", "birthday candles")
        keep = FakeKeep([GList("shop", "Shop", [item])])
        with self.assertRaises(PwError) as caught:
            self.go(keep)
        self.assertIn("Sheets write failed", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertFalse(item.deleted)
        self.assertEqual(keep.syncs, 0)
        self.assertEqual(rows(self.be, "List"), [])

    def test_failed_keep_delete_then_rerun_does_not_double_add(self):
        say(self.be, [{"op": "set_item", "item": "eggs", "aliases": "large eggs"}])
        self.be.read_calls = self.be.write_calls = 0
        eggs, candles = Item("1", "Large Eggs"), Item("2", "birthday candles")
        shop = GList("shop", "Shop", [eggs, candles])
        keep = FakeKeep([shop], fail_syncs=1)
        code, out = self.go(keep)
        self.assertEqual(code, 3, out)
        self.assertIn("imported, Keep cleanup failed, next run will retry safely", out)
        self.assertFalse(eggs.deleted or candles.deleted)
        self.assertEqual(len(rows(self.be, "List")), 2)
        ids = [r["id"] for r in rows(self.be, "List")]
        self.be.read_calls = self.be.write_calls = 0
        code, out = self.go(keep)
        self.assertEqual(code, 0, out)
        self.assertIn("already recorded", out)
        self.assertEqual([r["id"] for r in rows(self.be, "List")], ids)
        self.assertEqual((self.be.read_calls, self.be.write_calls), (1, 0))
        self.assertEqual(shop.items, [])

    def test_dry_run_writes_and_deletes_nothing(self):
        say(self.be, [{"op": "set_item", "item": "eggs", "aliases": "large eggs"}])
        self.be.read_calls = self.be.write_calls = 0
        eggs, candles = Item("1", "Large Eggs"), Item("2", "birthday candles")
        keep = FakeKeep([GList("shop", "Shop", [eggs, candles])])
        code, out = self.go(keep, dry_run=True, as_json=True)
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(payload["cleanup"], "dry-run")
        self.assertEqual([(a["item"], a["text"]) for a in payload["added"]],
                         [("eggs", "Large Eggs"), ("", "birthday candles")])
        self.assertEqual(payload["stayed"], [])
        self.assertEqual((self.be.read_calls, self.be.write_calls, keep.syncs), (1, 0, 0))
        self.assertFalse(eggs.deleted or candles.deleted)
        self.assertEqual(rows(self.be, "List"), [])

    def test_a_title_must_match_one_list(self):
        milk, bread = Item("1", "milk"), Item("2", "bread")
        keep = FakeKeep([GList("a", "Shop", [milk]), GList("b", "Shop", [bread])])
        with self.assertRaises(PwError) as caught:
            self.go(keep)
        self.assertIn("2", str(caught.exception))
        self.assertEqual(self.be.read_calls, 0)
        self.assertFalse(milk.deleted or bread.deleted)
        with self.assertRaises(PwError) as caught:
            self.go(FakeKeep([GList("a", "Other", [milk])]))
        self.assertIn("0", str(caught.exception))

    def test_an_unknown_person_deletes_nothing(self):
        item = Item("1", "milk")
        before = len(rows(self.be, "Sources"))
        with self.assertRaises(PwError) as caught:
            self.go(FakeKeep([GList("shop", "Shop", [item])]), by="eric")
        self.assertIn("Unknown person", str(caught.exception))
        self.assertNotIn("new_source", str(caught.exception))
        self.assertEqual(len(rows(self.be, "Sources")), before)
        self.assertEqual(rows(self.be, "List"), [])
        self.assertFalse(item.deleted)
        self.assertEqual(self.be.write_calls, 0)

    def test_mode_0644_credentials_are_refused(self):
        path = self.creds(0o644)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
        book = os.path.join(self.home, "book.json")
        err = io.StringIO()
        with redirect_stderr(err):
            code = cli.main(["--file", book, "keep-import", "--credentials", path, "--list", "Shop", "--by", "alex"])
        self.assertEqual(code, 1)
        self.assertIn("0600", err.getvalue())
        self.assertNotIn(TOKEN, err.getvalue())
        self.assertFalse(os.path.exists(book))

    def test_master_token_is_absent_from_an_auth_error(self):
        path = self.creds(0o600)

        def boom(email, token):
            raise RuntimeError(f"login rejected for {token}")

        orig = keep_import.connect
        keep_import.connect = boom
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["keep-import", "--credentials", path, "--list", "Shop", "--by", "alex"])
        finally:
            keep_import.connect = orig
        blob = out.getvalue() + err.getvalue()
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, blob)
        self.assertIn("Keep import failed", blob)
        self.assertIn("[redacted]", blob)

    def test_deadline_after_the_commit_exits_partial(self):
        path = self.creds(0o600)
        item = Item("1", "birthday candles")
        keep = FakeKeep([GList("shop", "Shop", [item])], alarm_sync=True)
        args = self.args(path)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            keep_import.command(args, keep=keep, workbook=self.wb)
        blob = out.getvalue() + err.getvalue()
        self.assertEqual(args.exit_code, 3)
        self.assertIn(keep_import.CLEANUP_FAILED, blob)
        self.assertNotIn(TOKEN, blob)
        self.assertEqual([r["ref"] for r in rows(self.be, "List")], ["keep:1"])

    def test_an_unexpected_error_does_not_leak_the_token(self):
        path = self.creds(0o600)

        class Boom(FakeKeep):
            def get(self, node_id):
                raise RuntimeError(f"parser blew up {TOKEN}")

        def fake_connect(email, token):
            return Boom([])

        orig = keep_import.connect
        keep_import.connect = fake_connect
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["keep-import", "--credentials", path, "--list", "Shop", "--by", "alex"])
        finally:
            keep_import.connect = orig
        blob = out.getvalue() + err.getvalue()
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, blob)
        self.assertNotIn("Traceback", blob)
        self.assertIn("Keep import failed", blob)

    def test_deadline_before_the_commit_deletes_nothing(self):
        path = self.creds(0o600)
        item = Item("1", "milk")
        keep = FakeKeep([GList("list-1", "Shop", [item])], alarm=True)
        args = self.args(path)
        err = io.StringIO()
        with redirect_stderr(err):
            keep_import.command(args, keep=keep, workbook=self.wb)
        self.assertEqual(args.exit_code, 1)
        self.assertIn("deadline", err.getvalue())
        self.assertNotIn(TOKEN, err.getvalue())
        self.assertFalse(item.deleted)
        self.assertEqual(keep.syncs, 0)
        self.assertEqual((self.be.read_calls, self.be.write_calls), (0, 0))
        self.assertEqual(rows(self.be, "List"), [])

    def test_session_timeout_is_only_for_this_command(self):
        seen = {}

        class Requests:
            class Session:
                def request(self, method, url, **kwargs):
                    seen["timeout"] = kwargs.get("timeout")
                    return "ok"

        original = Requests.Session.request
        with keep_import._requests_timeout(Requests):
            got = Requests.Session().request("GET", "https://keep.example/changes")
            self.assertEqual((got, seen["timeout"]), ("ok", keep_import.KEEP_TIMEOUT))
            # An explicit timeout is left alone.
            Requests.Session().request("GET", "https://keep.example/changes", timeout=3)
            self.assertEqual(seen["timeout"], 3)
        self.assertIs(Requests.Session.request, original)


if __name__ == "__main__":
    unittest.main()
