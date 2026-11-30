"""Offline backup of a desktop workspace on macOS and other POSIX hosts."""
from contextlib import closing
import fcntl
from pathlib import Path
import shutil
import sqlite3
import tempfile


def backup_workspace(root: Path, destination: Path) -> None:
    root = root.resolve(strict=True)
    destination = destination.parent.resolve(strict=True) / destination.name
    if destination == root or root in destination.parents:
        raise ValueError("Use a new backup directory outside the workspace")

    database = root / "jobs.sqlite3"
    jobs = root / "jobs"
    lease = root / "workspace.lock"
    if any(path.is_symlink() for path in (database, jobs, lease)):
        raise ValueError("Workspace paths must not be symlinks")
    if not database.is_file() or not jobs.is_dir() or not lease.is_file():
        raise ValueError("Expected an initialized desktop workspace")

    with lease.open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Quit ReactQM before backing up its workspace") from error

        destination.mkdir(mode=0o700)
        try:
            with tempfile.TemporaryDirectory(prefix=".workspace-backup-", dir=destination.parent) as stage:
                copy = Path(stage) / "workspace"
                copy.mkdir(mode=0o700)
                (copy / "workspace.lock").touch(mode=0o600)
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
                    with closing(sqlite3.connect(copy / database.name)) as backup:
                        source.backup(backup)
                        if backup.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                            raise ValueError("Backup SQLite integrity check failed")
                shutil.copytree(jobs, copy / "jobs", symlinks=True)
                for name in ("workspace.json", "layout.json", "panel-geometry.json"):
                    path = root / name
                    if path.is_symlink() or path.exists():
                        shutil.copy2(path, copy / name, follow_symlinks=False)
                if any(path.is_symlink() for path in copy.rglob("*")):
                    raise ValueError("Backup contains a symlink")
                copy.replace(destination)
        except BaseException:
            if destination.is_dir() and not any(destination.iterdir()):
                destination.rmdir()
            raise
