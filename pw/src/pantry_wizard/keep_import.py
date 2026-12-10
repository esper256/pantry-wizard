"""Unchecked lines from one Google Keep list, onto the shopping list.

Unofficial (gkeepapi; Google can break it). ``ref`` is ``keep:<id>``, so a
retry skips rows already on List or Log. Exact slug match only. Empty,
multi-line, over 80 characters, or ambiguous text stays in Keep.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import sys
import time

from . import ops
from .errors import PwError

KEEP_TIMEOUT = 10
TEXT_MAX = 80
CLEANUP_FAILED = "imported, Keep cleanup failed, next run will retry safely"
# Same tabs ops.apply loads, so that load does not start a second read.
_TABS = ("Config", "Sources", "List", "Items", "Log", "Questions", "Products", "Notes")
_patched = None  # (Session class, original request) while this command is in flight
_prev_alarm = None


class _Deadline(Exception):
    """SIGALRM. Exit 1 if it fires before the sheet commit, else exit 3."""


class _Quiet:
    read_calls = 0
    write_calls = 0


def _alarm(signum, frame):
    raise _Deadline()


def _scrub(text: str, secret: str) -> str:
    return text.replace(secret, "[redacted]") if secret and secret in text else text


def _public(prefix: str, exc: BaseException, secret: str) -> str:
    detail = _scrub(str(exc), secret)
    if secret and secret in detail:
        detail = type(exc).__name__
    return f"{prefix}: {detail}" if detail else prefix


def load_credentials(path: str) -> tuple[str, str]:
    """``{"email", "master_token"}``. Refuse a mode looser than 0600.

    Errors name the path and the mode only, never the token.
    """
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


def _patch_requests(requests_mod) -> None:
    """10s timeout on every Session in this command, including gpsoauth's.

    gkeepapi leaves ``keep._keep_api._session`` with no timeout. Patching the
    class covers that session and any Session built later. Restored at the end.
    """
    global _patched
    if _patched is not None:
        return
    cls = requests_mod.Session
    original = cls.request

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", KEEP_TIMEOUT)
        return original(self, method, url, **kwargs)

    cls.request = request
    _patched = (cls, original)


def _restore_requests() -> None:
    global _patched
    if _patched is None:
        return
    cls, original = _patched
    cls.request = original
    _patched = None


def connect(email: str, token: str):
    """``authenticate(..., sync=False)``, then one ``sync()``."""
    try:
        import gkeepapi
        import requests
    except ImportError:
        raise PwError("Install Keep support with: pip install 'pantry-wizard[keep]'") from None
    _patch_requests(requests)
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
    matches = [n for n in keep.all() if getattr(n, "title", None) == spec and _is_list(n)
               and not getattr(n, "trashed", False)]
    if len(matches) != 1:
        raise PwError(f"Keep list {spec!r} matched {len(matches)} lists")
    return matches[0]


def _stay(text: str) -> str | None:
    if not text.strip():
        return "empty"
    if "\n" in text or "\r" in text or len(text) > TEXT_MAX:
        return "not understood"
    return None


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
    """Add ops for the sheet. A bad one stays behind so it cannot abort the batch."""
    index, batch, stayed = _index(wb), [], []
    for item in pending:
        text = "" if item.text is None else str(item.text)
        keys = index.get(ops.slug(text), ())
        if len(keys) != 1 and keys:
            stayed.append({"text": text, "reason": "not understood", "id": str(item.id)})
            continue
        op = {"op": "add", "text": text, "ref": f"keep:{item.id}", "raw": f"{text} (Google Keep)"}
        if len(keys) == 1:
            op["item"] = next(iter(keys))
        if not text.strip() or (op.get("item") and wb.t("Items").get(op["item"]) is None):
            stayed.append({"text": text, "reason": "not understood", "id": str(item.id)})
            continue
        batch.append((item, op))
    return batch, stayed


def _show(entry: dict) -> str:
    text = str(entry["text"]).strip()
    return f"{text} ({entry['item']} item)" if entry.get("item") else text


def _quote(text: str) -> str:
    shown = " ".join(str(text).split())
    return json.dumps(shown[:40].rstrip() + "…" if len(shown) > 40 else shown, ensure_ascii=False)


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
    except Exception:
        # The sheet commit already landed, so a deadline here is a failed
        # cleanup. The ref makes the next run delete these without adding again.
        return CLEANUP_FAILED
    return "ok"


def import_list(keep, *, spec: str, by: str, workbook, dry_run: bool = False,
                as_json: bool = False, secret: str = "") -> int:
    """Import ``spec``. ``workbook`` is called only when a row needs the sheet."""
    unchecked = [i for i in find_list(keep, spec).unchecked if not getattr(i, "deleted", False)]
    if not unchecked:
        _emit([], [], [], None, as_json=as_json, secret=secret, nothing=True)
        return 4
    stayed, pending = [], []
    for item in unchecked:
        text = "" if item.text is None else str(item.text)
        why = _stay(text)
        if why:
            stayed.append({"text": text, "reason": why, "id": str(item.id)})
        else:
            pending.append(item)
    batch, results, cleanup = [], None, ("dry-run" if dry_run else "not needed")
    if pending:
        wb = workbook() if callable(workbook) else workbook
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
                cleanup = _delete(keep, batch, results)
    added, already = [], []
    for (item, op), result in zip(batch, results or [], strict=True):
        entry = {"text": op["text"], "item": op.get("item", ""), "ref": op["ref"], "id": str(item.id)}
        if result.get("skipped") == "already recorded":
            already.append(entry)
        elif "added" in result:
            added.append(entry)
        else:
            stayed.append({"text": op["text"], "reason": "not understood", "id": str(item.id)})
    _emit(added, already, stayed, cleanup, as_json=as_json, secret=secret)
    return 3 if cleanup == CLEANUP_FAILED or stayed else 0


def command(args, *, keep=None, opener=None, workbook=None):
    """One import. Sets ``args.exit_code`` and returns the backend that was used."""
    global _prev_alarm
    holder, cache = [_Quiet()], []
    deadline_at = time.monotonic() + args.deadline
    args.exit_code = 1

    def open_wb():
        if cache:
            return cache[0]
        if workbook is not None:
            wb = workbook() if callable(workbook) else workbook
            backend = wb.backend
        else:
            from .cli import _backend
            from .store import Workbook
            backend = _backend(args)
            wb = Workbook(backend, agent=args.agent)
        if hasattr(backend, "deadline"):
            backend.deadline = deadline_at
        holder[0] = backend
        cache.append(wb)
        return wb

    try:
        if args.deadline < 1:
            raise PwError("--deadline must be at least 1 second")
        _prev_alarm = signal.signal(signal.SIGALRM, _alarm)
        signal.alarm(int(args.deadline))
        path = args.credentials or os.environ.get("PW_KEEP_CREDENTIALS")
        spec = args.keep_list or os.environ.get("PW_KEEP_LIST")
        by = args.by or os.environ.get("PW_KEEP_BY")
        if not path or not spec or not by:
            raise PwError("Set PW_KEEP_CREDENTIALS, PW_KEEP_LIST and PW_KEEP_BY (flags override).")
        email, token = load_credentials(path)
        if keep is None:
            try:
                keep = (opener or connect)(email, token)
            except _Deadline:
                raise
            except PwError:
                raise
            except Exception as exc:
                raise PwError(_public("Keep login failed", exc, token)) from None
        args.exit_code = import_list(
            keep, spec=spec, by=by, workbook=open_wb, dry_run=bool(args.dry_run),
            as_json=bool(args.json), secret=token)
    except _Deadline:
        print("pw: deadline exceeded", file=sys.stderr)
        args.exit_code = 1
    finally:
        signal.alarm(0)
        if _prev_alarm is not None:
            signal.signal(signal.SIGALRM, _prev_alarm)
            _prev_alarm = None
        _restore_requests()
    return holder[0]
