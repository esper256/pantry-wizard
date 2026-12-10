"""Unchecked lines from one Google Keep list, onto the shopping list.

Unofficial (gkeepapi). ``ref`` ``keep:<id>`` skips a retry. Exact slug only;
empty, multi-line, over 80 characters, or ambiguous text stays in Keep.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import sys
import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

from . import ops
from .errors import PwError

KEEP_TIMEOUT = 10
TEXT_MAX = 80
CLEANUP_FAILED = "imported, Keep cleanup failed, next run will retry safely"
_TABS = ("Config", "Sources", "List", "Items", "Log", "Questions", "Products", "Notes")  # ops.apply's load


class _Deadline(Exception):
    pass


def _alarm(signum, frame):
    raise _Deadline()


def _scrub(text: str, secret: str) -> str:
    return text.replace(secret, "[redacted]") if secret and secret in text else text


def _public(prefix: str, exc: BaseException, secret: str) -> str:
    detail = _scrub(str(exc), secret)
    return f"{prefix}: {detail}" if detail else prefix


def load_credentials(path: str) -> tuple[str, str]:
    """``{"email", "master_token"}`` from a file no looser than 0600. Never echoes the token."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        raise PwError(f"Cannot read Keep credentials at {path}") from None
    if mode & ~0o600:
        raise PwError(f"Refusing Keep credentials at {path}: mode {mode:04o} is looser than 0600")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError:
        raise PwError(f"Keep credentials at {path} are not valid JSON") from None
    except OSError:
        raise PwError(f"Cannot read Keep credentials at {path}") from None
    if not isinstance(data, dict) or not data.get("email") or not data.get("master_token"):
        raise PwError(f"Keep credentials at {path} need email and master_token")
    return str(data["email"]), str(data["master_token"])


@contextmanager
def _requests_timeout(requests_mod):
    cls = requests_mod.Session
    original = cls.request

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", KEEP_TIMEOUT)
        return original(self, method, url, **kwargs)

    cls.request = request
    try:
        yield
    finally:
        cls.request = original


def connect(email: str, token: str):
    try:
        import gkeepapi
    except ImportError:
        raise PwError("Install Keep support with: pip install 'pantry-wizard[keep]'") from None
    keep = gkeepapi.Keep()
    try:
        keep.authenticate(email, token, sync=False)
        keep.sync()
    except _Deadline:
        raise
    except Exception as exc:
        raise PwError(_public("Keep login failed", exc, token)) from None
    return keep


def _is_list(note) -> bool:
    return note is not None and hasattr(note, "unchecked")


def find_list(keep, spec: str):
    found = keep.get(spec) if hasattr(keep, "get") else None
    if _is_list(found):
        return found
    if found is not None:
        raise PwError(f"Keep note {spec!r} is not a list")
    matches = [n for n in keep.all()
               if getattr(n, "title", None) == spec and _is_list(n) and not getattr(n, "trashed", False)]
    if len(matches) != 1:
        raise PwError(f"Keep list {spec!r} matched {len(matches)} lists")
    return matches[0]


def _index(wb) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for row in wb.t("Items").rows:
        slugs = {row["item"], ops.slug(row["name"])}
        slugs.update(ops.slug(a) for a in ops.split_list(row.get("aliases") or ""))
        for key in filter(None, slugs):
            found.setdefault(key, set()).add(row["item"])
    return found


def _person(wb, by: str) -> None:
    key = ops.slug(by)
    if key and wb.t("Sources").get(f"person:{key}") is not None:
        return
    known = sorted(r["source"].split(":", 1)[1]
                   for r in wb.t("Sources").rows if r["source"].startswith("person:"))
    raise PwError(f"Unknown person {by!r}. Known: {known or 'none yet'}.")


def _ops(wb, pending: list) -> tuple[list, list]:
    index, batch, stayed = _index(wb), [], []
    for item in pending:
        text = "" if item.text is None else str(item.text)
        keys = index.get(ops.slug(text), ())
        if len(keys) != 1 and keys:
            stayed.append({"text": text, "reason": "not understood"})
            continue
        op = {"op": "add", "text": text, "ref": f"keep:{item.id}", "raw": f"{text} (Google Keep)"}
        if len(keys) == 1:
            op["item"] = next(iter(keys))
        batch.append((item, op))
    return batch, stayed


def _show(entry: dict) -> str:
    text = str(entry["text"]).strip()
    return f"{text} ({entry['item']} item)" if entry.get("item") else text


def _quote(text: str) -> str:
    shown = " ".join(str(text).split())
    short = (shown[:40].rstrip() + "…") if len(shown) > 40 else shown
    return json.dumps(short, ensure_ascii=False)


def _emit(added, already, stayed, cleanup, *, as_json: bool, secret: str, nothing: bool = False) -> None:
    payload = {"added": added, "already_recorded": already, "stayed": stayed, "cleanup": cleanup}
    if nothing and not as_json:
        text = "nothing to import"
    elif as_json:
        text = json.dumps(payload, indent=1, ensure_ascii=False)
    else:
        parts = []
        if added:
            parts.append("added: " + ", ".join(_show(row) for row in added))
        if already:
            parts.append("already recorded: " + ", ".join(_show(row) for row in already))
        if stayed:
            parts.append("stayed: " + ", ".join(f"{_quote(row['text'])} ({row['reason']})" for row in stayed))
        parts.append("keep cleanup: " + str(cleanup))
        text = "; ".join(parts)
    print(_scrub(text, secret))


def _delete(keep, batch, results) -> str:
    doomed = [item for (item, _), result in zip(batch, results, strict=True)
              if "added" in result or result.get("skipped") == "already recorded"]
    if not doomed:
        return "ok"
    try:
        for item in doomed:
            item.delete()
        keep.sync()
    except _Deadline:
        raise
    except Exception:
        return CLEANUP_FAILED
    return "ok"


def import_list(keep, *, spec: str, by: str, workbook, dry_run: bool = False,
                as_json: bool = False, secret: str = "", committed=None) -> int:
    unchecked = list(find_list(keep, spec).unchecked)
    if not unchecked:
        _emit([], [], [], None, as_json=as_json, secret=secret, nothing=True)
        return 4
    stayed, pending = [], []
    for item in unchecked:
        text = "" if item.text is None else str(item.text)
        if not text.strip():
            why = "empty"
        elif "\n" in text or "\r" in text or len(text) > TEXT_MAX:
            why = "not understood"
        else:
            why = None
        if why:
            stayed.append({"text": text, "reason": why})
        else:
            pending.append(item)
    batch, results, cleanup = [], None, ("dry-run" if dry_run else "not needed")
    if pending:
        wb = workbook()
        wb.load(*_TABS)
        _person(wb, by)
        batch, stayed_more = _ops(wb, pending)
        stayed.extend(stayed_more)
        if batch:
            try:
                results = ops.apply(wb, [op for _, op in batch], by=by, check=dry_run)
            except _Deadline:
                raise
            except PwError:
                raise
            except Exception as exc:
                raise PwError(_public("Sheets write failed", exc, secret)) from None
            if not dry_run:
                if committed is not None:
                    committed[0] = True  # apply has committed; a later deadline is a failed cleanup
                cleanup = _delete(keep, batch, results)
    added, already = [], []
    for (item, op), result in zip(batch, results or [], strict=True):
        entry = {"text": op["text"], "item": op.get("item", ""), "ref": op["ref"]}
        if result.get("skipped") == "already recorded":
            already.append(entry)
        elif "added" in result:
            added.append(entry)
        else:
            stayed.append({"text": op["text"], "reason": "not understood"})
    _emit(added, already, stayed, cleanup, as_json=as_json, secret=secret)
    return 3 if cleanup == CLEANUP_FAILED or stayed else 0


def command(args, *, keep=None, workbook=None):
    committed = [False]
    opened = []
    deadline_at = time.monotonic() + args.deadline
    args.exit_code = 1
    token = ""
    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(int(args.deadline))

    def open_wb():
        if opened:
            return opened[0]
        if workbook is not None:
            wb = workbook()
        else:
            from .cli import _backend
            from .store import Workbook
            backend = _backend(args)
            if hasattr(backend, "deadline"):
                backend.deadline = deadline_at
            wb = Workbook(backend, agent=args.agent)
        opened.append(wb)
        return wb

    try:
        path = args.credentials or os.environ.get("PW_KEEP_CREDENTIALS")
        spec = args.keep_list or os.environ.get("PW_KEEP_LIST")
        by = args.by or os.environ.get("PW_KEEP_BY")
        if not path or not spec or not by:
            raise PwError("Set PW_KEEP_CREDENTIALS, PW_KEEP_LIST and PW_KEEP_BY (flags override).")
        email, token = load_credentials(path)
        limit = nullcontext()
        if keep is None:
            try:
                import requests
            except ImportError:
                requests = None
            if requests is not None:
                limit = _requests_timeout(requests)
        with limit:
            if keep is None:
                keep = connect(email, token)
            args.exit_code = import_list(
                keep, spec=spec, by=by, workbook=open_wb, dry_run=bool(args.dry_run),
                as_json=bool(args.json), secret=token, committed=committed)
    except _Deadline:
        if committed[0]:
            print(CLEANUP_FAILED)
            args.exit_code = 3
        else:
            print("pw: deadline exceeded", file=sys.stderr)
            args.exit_code = 1
    except PwError:
        raise
    except Exception as exc:
        raise PwError(_public("Keep import failed", exc, token)) from None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    return opened[0].backend if opened else SimpleNamespace(read_calls=0, write_calls=0)
