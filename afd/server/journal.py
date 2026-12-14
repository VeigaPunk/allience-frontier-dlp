"""An atomic journal and process identity for crash-safe server restoration."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
from pathlib import Path
from typing import Any, Dict, Optional

from afd.contracts import Busy, runtime_dir


def process_start(pid: int) -> Optional[str]:
    """Linux process start ticks, read without splitting the command name."""
    try:
        data = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8")
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return None
    close = data.rfind(") ")
    if close < 0:
        return None
    fields = data[close + 2 :].split()
    return fields[19] if len(fields) > 19 else None


def process_alive(identity: Any) -> bool:
    if not isinstance(identity, dict):
        return False
    try:
        pid = int(identity["pid"])
        started = str(identity["start"])
    except (KeyError, TypeError, ValueError):
        return False
    return pid > 0 and started not in ("", "0", "None") and process_start(pid) == started


def self_identity() -> Dict[str, Any]:
    pid = os.getpid()
    return {"pid": pid, "start": process_start(pid) or "0"}


class Journal:
    path: Path

    def __init__(self, data: Dict[str, Any], path: Optional[Path] = None) -> None:
        self.path = path or runtime_dir() / "tap.json"
        self.data = data

    @classmethod
    def load(cls) -> Optional["Journal"]:
        path = runtime_dir() / "tap.json"
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return cls(data, path)

    def save(self) -> None:
        """Commit every pending operation before pactl performs it."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.path.with_name(".%s.%d.tmp" % (self.path.name, os.getpid()))
        encoded = json.dumps(self.data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(encoded + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(str(temporary), stat.S_IRUSR | stat.S_IWUSR)
        os.replace(str(temporary), str(self.path))

    def discard(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


class TapLock:
    """An advisory per-runtime lock; the kernel releases it after SIGKILL."""

    def __init__(self) -> None:
        self.path = runtime_dir() / "tap.lock"
        self.handle = self.path.open("a+")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise Busy("another afd tap is open; stop it or run repair before opening a new one")
            raise

    def release(self) -> None:
        if self.handle.closed:
            return
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
