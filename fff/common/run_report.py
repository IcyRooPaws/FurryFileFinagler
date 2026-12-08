"""What a stage of ``fff daily`` did, recorded for the daily report (``fff.cli.daily_report``).

``fff daily`` runs each stage as its own ``fff`` process with ``FFF_RUN_REPORT_DIR`` (where to
write) and ``FFF_RUN_STAGE`` (which stage this is) set. When they are, ``install()`` (run on
``import fff``) makes this process record, as JSON lines in ``<dir>/<stage>_<pid>.jsonl``:

* every file operation: the standard file functions that ``fff.common.protected`` guards
  (plus copies) are wrapped once more, so every move, rename, copy, delete, Recycle Bin send
  and folder removal is recorded with its paths, whether it worked and why not. An operation
  made inside another (shutil.move renaming, rmtree deleting each file) counts once, as the
  outer one. Files the toolkit keeps for itself (logs, caches, locks, config, temp files)
  are left out;
* every log record at WARNING or above, from any logger, including the ``[ERROR]`` and
  ``[WARNING]`` lines print-based commands print (``fff.common.logging.PrintToLog``);
* what the stage reports itself: ``count``, ``value``, ``item``, grouped by ``step``.

Without those variables (any command run by hand) nothing is wrapped and the reporting calls
do nothing, so stages can call them unconditionally. Recording never raises: a report that
can't be written must not fail the stage.
"""
from __future__ import annotations

import atexit
import functools
import json
import logging
import os
import pathlib
import shutil
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime

ENV_DIR = "FFF_RUN_REPORT_DIR"
ENV_STAGE = "FFF_RUN_STAGE"
MAX_TEXT = 4000   # a log message or traceback longer than this is cut

_lock = threading.RLock()  # re-entrant: a signal handler may log while a line is being written
_local = threading.local()
_file = None
_disabled = False
_installed = False


def active() -> bool:
    return bool(os.environ.get(ENV_DIR)) and not _disabled


def _stack() -> list[str]:
    stack = getattr(_local, "steps", None)
    if stack is None:
        stack = _local.steps = []
    return stack


def current_step() -> str:
    return " › ".join(_stack())


def _emit(event: dict) -> None:
    global _file, _disabled
    if not active():
        return
    event.setdefault("step", current_step())
    event["t"] = datetime.now().strftime("%H:%M:%S")
    try:
        line = json.dumps(event, ensure_ascii=False, default=str)
        with _lock:
            if _file is None:
                directory = pathlib.Path(os.environ[ENV_DIR])
                directory.mkdir(parents=True, exist_ok=True)
                stage = os.environ.get(ENV_STAGE) or "stage"
                _file = open(directory / f"{stage}_{os.getpid()}.jsonl", "a", encoding="utf-8")
            _file.write(line + "\n")
            _file.flush()
    except Exception:  # never let the report break the stage it reports on
        _disabled = True


def _close() -> None:
    global _file
    with _lock:
        if _file is not None:
            try:
                _file.close()
            except OSError:
                pass
            _file = None


# --- what stages report themselves ------------------------------------------------------

def count(name: str, n: int = 1) -> None:
    """Add ``n`` to a number shown in the report (summed over the whole stage, per step)."""
    if not active():
        return
    try:
        n = int(n or 0)
    except (TypeError, ValueError):  # a caller passed a function's result that isn't a number
        return
    if n:
        _emit({"type": "count", "name": name, "n": n})


def value(name: str, value) -> None:
    """A number or fact as it stands (e.g. total tracked sources); the last one reported wins."""
    if active():
        _emit({"type": "value", "name": name, "value": value})


def item(kind: str, **fields) -> None:
    """One thing the stage did that isn't a file operation (a download, a favorite added,
    a source found). ``kind`` groups them in the report; ``fields`` become its columns."""
    if active():
        _emit({"type": "item", "kind": kind, "fields": fields})


@contextmanager
def step(name: str):
    """Group what happens inside under ``name`` (nested steps read 'Outer › Inner')."""
    stack = _stack()
    stack.append(name)
    try:
        yield
    finally:
        stack.pop()


# --- file operations ----------------------------------------------------------------------

def _norm(path) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.fsdecode(os.fspath(path))))
    except (TypeError, ValueError):
        return ""


def _ignored_roots() -> tuple[str, ...]:
    """Worked out once, by install() before anything is wrapped: tempfile.gettempdir() deletes a
    probe file while holding tempfile's lock, so calling it from a wrapper would deadlock."""
    roots = getattr(_ignored_roots, "cache", None)
    if roots is None:
        from fff.common import paths
        candidates = [tempfile.gettempdir(), paths.LOG_DIR, paths.CACHE_DIR, paths.LOCK_DIR, paths.CONFIG_DIR,
                      paths.ROOT / ".venv", os.environ.get(ENV_DIR, "")]
        roots = _ignored_roots.cache = tuple(r for r in (_norm(c) for c in candidates if c) if r)
    return roots


def _ignored(path: str) -> bool:
    return not path or any(path == r or path.startswith(r + os.sep) for r in _ignored_roots())


def _display(path) -> str:
    try:
        return os.path.abspath(os.fsdecode(os.fspath(path)))
    except (TypeError, ValueError):
        return str(path)


def _record(op: str, src, dst=None, error: BaseException | None = None) -> None:
    depth = getattr(_local, "depth", 0)
    _local.depth = depth + 1  # whatever recording itself does is not recorded
    try:
        _record_event(op, src, dst, error)
    finally:
        _local.depth = depth


def _record_event(op: str, src, dst, error: BaseException | None) -> None:
    paths_ = [p for p in (_norm(src), _norm(dst) if dst is not None else None) if p is not None]
    if all(_ignored(p) for p in paths_):
        return
    event = {"type": "file", "op": op, "src": _display(src), "ok": error is None}
    if dst is not None:
        event["dst"] = _display(dst)
    if error is not None:
        event["error"] = f"{type(error).__name__}: {error}"[:MAX_TEXT]
    _emit(event)


def _outermost(func, describe):
    """Wrap ``func`` so the outermost call records ``describe(*args) -> (op, src, dst)``."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        depth = getattr(_local, "depth", 0)
        if depth or not active():
            return func(*args, **kwargs)
        _local.depth = depth + 1
        try:
            result = func(*args, **kwargs)
        except BaseException as exc:
            _local.depth = depth
            try:
                _record(*describe(*args), error=exc)
            except Exception:
                pass
            raise
        _local.depth = depth
        try:
            op, src, dst = describe(*args, result=result)
            _record(op, src, dst)
        except Exception:
            pass
        return result
    wrapper.__fff_recorded__ = True
    if getattr(func, "__fff_protected__", False):
        wrapper.__fff_protected__ = True
    return wrapper


def _rename_op(src, dst) -> str:
    try:
        same = os.path.dirname(_norm(src)) == os.path.dirname(_norm(dst))
    except Exception:
        same = False
    return "rename" if same else "move"


def _move_target(src, dst, result=None):
    if result is not None:
        return result
    if os.path.isdir(dst):
        return os.path.join(dst, os.path.basename(os.fspath(src).rstrip("\\/")))
    return dst


def _describe_move(src, dst, *rest, result=None):
    return "move", src, _move_target(src, dst, result)


def _describe_copy(src, dst, *rest, result=None):
    return "copy", src, _move_target(src, dst, result)


def _describe_rename(src, dst, *rest, result=None):
    return _rename_op(src, dst), src, dst


def _describe_path_rename(self, target, *rest, result=None):
    return _rename_op(self, target), self, target


def _describe(op):
    def describe(path, *rest, result=None):
        return op, path, None
    return describe


def _describe_trash(paths, *rest, result=None):
    if isinstance(paths, (list, tuple)):
        if len(paths) != 1:
            return "recycle", "; ".join(os.fspath(p) for p in paths), None
        paths = paths[0]
    return "recycle", paths, None


def _patch(owner, name, describe):
    current = getattr(owner, name, None)
    if current is not None and not getattr(current, "__fff_recorded__", False):
        setattr(owner, name, _outermost(current, describe))


def _patch_files() -> None:
    _patch(shutil, "move", _describe_move)
    _patch(shutil, "copy", _describe_copy)
    _patch(shutil, "copy2", _describe_copy)
    _patch(shutil, "copyfile", _describe_copy)
    _patch(shutil, "rmtree", _describe("delete folder"))
    _patch(os, "rename", _describe_rename)
    _patch(os, "replace", _describe_rename)
    _patch(os, "renames", _describe_rename)
    _patch(os, "remove", _describe("delete"))
    _patch(os, "unlink", _describe("delete"))
    _patch(os, "rmdir", _describe("remove folder"))
    _patch(pathlib.Path, "rename", _describe_path_rename)
    _patch(pathlib.Path, "replace", _describe_path_rename)
    _patch(pathlib.Path, "unlink", _describe("delete"))
    _patch(pathlib.Path, "rmdir", _describe("remove folder"))
    try:
        import send2trash
    except ImportError:
        pass
    else:
        _patch(send2trash, "send2trash", _describe_trash)


# --- warnings and errors --------------------------------------------------------------------

def _patch_logging() -> None:
    original = logging.Logger.callHandlers
    if getattr(original, "__fff_recorded__", False):
        return

    @functools.wraps(original)
    def callHandlers(self, record):
        if record.levelno >= logging.WARNING and active() and not getattr(_local, "logging", False):
            _local.logging = True
            try:
                message = record.getMessage()
                if record.exc_info:
                    message += "\n" + logging.Formatter().formatException(record.exc_info)
                _emit({"type": "log", "level": record.levelname, "logger": record.name,
                       "message": message[:MAX_TEXT]})
            except Exception:
                pass
            finally:
                _local.logging = False
        return original(self, record)

    callHandlers.__fff_recorded__ = True
    logging.Logger.callHandlers = callHandlers


def install() -> None:
    """Start recording, if this process is a ``fff daily`` stage. Safe to call more than once."""
    global _installed
    if _installed or not os.environ.get(ENV_DIR):
        return
    _installed = True
    _ignored_roots()
    _patch_files()
    _patch_logging()
    atexit.register(_close)
