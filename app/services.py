from contextlib import ExitStack, closing, contextmanager, suppress
import errno
import fcntl
import hashlib
from itertools import chain
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .database import Database
from .edge import EdgeRevocations
from .witness import Witness
from .errors import AppError, CurrentVersionError, MissingDatabase
from .settings import Settings
from .validation import display_name

log = logging.getLogger("mcm.storage")
TOKEN = re.compile(r"[0-9a-f]{64}")


def now():
    return datetime.now(timezone.utc).isoformat()


def next_update(previous):
    current = datetime.now(timezone.utc)
    last = datetime.fromisoformat(previous)
    return max(current, last + timedelta(microseconds=1)).isoformat()


def digest(path):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def version_matches(path, row):
    if path.parent.is_symlink() or path.parent.parent.is_symlink():
        raise OSError("unsafe private version directory")
    return (not path.is_symlink() and path.is_file()
            and path.stat().st_size == row["size"] and digest(path) == row["sha256"])


def sync_dir(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_copy(source: Path, destination: Path, mode=0o600):
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open_directory(destination.parent) as directory:
        atomic_copy_into(source, directory, destination.name, mode)


@contextmanager
def open_directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def atomic_output(directory, filename, mode, *, before_replace=None):
    temporary = ".pending-" + uuid.uuid4().hex
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as out:
            yield out
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def atomic_copy_into(source, directory, filename, mode):
    with source.open("rb") as src, atomic_output(directory, filename, mode) as out:
        shutil.copyfileobj(src, out, length=64 * 1024)


def copy_matching_version(path, directory, row, out) -> bool | None:
    """Return None for an unreadable candidate. Destination write failures propagate."""
    def open_candidate(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)

    try:
        src = open(path, "rb", opener=open_candidate)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ELOOP, errno.EISDIR, errno.ENOTDIR, errno.ENXIO}:
            return False
        return None
    with src:
        try:
            info = os.fstat(src.fileno())
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_size != row["size"]:
            return False
        out.seek(0)
        out.truncate()
        sha = hashlib.sha256()
        remaining = row["size"]
        while True:
            try:
                block = src.read(min(65536, remaining + 1))
            except OSError:
                return None
            if not block:
                return remaining == 0 and sha.hexdigest() == row["sha256"]
            if len(block) > remaining:
                return False
            out.write(block)
            sha.update(block)
            remaining -= len(block)


class Store:
    """One process, one write lock; durable intents bridge SQLite and files."""
    def __init__(self, settings: Settings):
        self.settings = settings
        self.root = settings.data_dir
        self.private = self.root / "private"
        self.published = settings.published_dir
        self.witness = Witness(settings.state_dir)
        self.edge = None
        self._state_lock = None
        self.incoming = self.private / ".incoming"
        self.lock = threading.RLock()
        self.snapshotting = False
        self.failed = False
        self.ready = False
        for directory, mode in [(self.root, 0o700), (self.root / "db", 0o700), (self.private, 0o700), (self.incoming, 0o700), (self.published, 0o755), (settings.state_dir, 0o700)]:
            directory.mkdir(parents=True, exist_ok=True, mode=mode)
            if directory.is_symlink():
                raise RuntimeError("数据目录不能是符号链接")
            os.chmod(directory, mode)
        self._lockfile = (self.root / "db" / ".writer.lock").open("a")
        try:
            fcntl.flock(self._lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = os.open(settings.state_dir / '.writer.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            self._state_lock = os.fdopen(fd, 'w')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = self.root / "db" / "manager.sqlite3"
            marker = path.with_name(".initialized")
            if path.is_symlink() or marker.is_symlink():
                raise RuntimeError("数据库路径异常")
            version = 0
            if path.exists():
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
                    version = con.execute("PRAGMA user_version").fetchone()[0]
            backups = self.root / "backups"
            legacy = self.root / "published"
            if legacy.is_symlink():
                raise MissingDatabase("旧发布目录不能是符号链接")
            if not version and (marker.exists() or self.witness.path.exists() or self.witness.path.is_symlink()
                                or (legacy.exists() and any(legacy.iterdir())) or any(p != self.incoming for p in self.private.iterdir())
                                or any(self.published.iterdir()) or backups.is_symlink()
                                or (backups.exists() and any(
                                    p.name != 'lost+found' or not stat.S_ISDIR(p.lstat().st_mode)
                                    for p in backups.iterdir()))
                                or any(path.parent.glob("manager.sqlite3-*"))):
                raise MissingDatabase("数据库缺失或未初始化，数据目录中仍有记录。已停止启动，请从加密备份恢复或人工核查。")
            self.db = Database(path)
            if not marker.exists():
                with marker.open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    os.fsync(stream.fileno())
                sync_dir(path.parent)
            self.edge = EdgeRevocations(settings)
            self.recover()
            self.edge.start()
        except Exception:
            self.close()
            raise

    def close(self):
        if self.edge:
            self.edge.close()
        if self._state_lock:
            self._state_lock.close()
        if not self._lockfile.closed:
            fcntl.flock(self._lockfile, fcntl.LOCK_UN)
            self._lockfile.close()

    def _row(self, con, config_id):
        row = con.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()
        if row is None:
            raise AppError(404, "配置不存在")
        return dict(row)

    def _view(self, row):
        row = dict(row)
        row.pop("token")
        row["enabled"] = bool(row["enabled"])
        return row

    def subscription_url(self, config_id):
        with self.db.connect() as con:
            token = self._row(con, config_id)["token"]
            return f"{self.settings.public_base_url}/s/{token}/profile.yaml"

    def check_revision(self, row, field, expected):
        if row[field] != expected:
            raise AppError(409, "配置已在其他页面修改，请刷新后重试", code="stale", current=self._view(row))

    def list(self):
        with self.db.connect() as con:
            return [self._view(r) for r in con.execute("SELECT * FROM configs ORDER BY created_at DESC, id")]

    def get(self, config_id):
        with self.db.connect() as con:
            return self._view(self._row(con, config_id))

    def preview(self, config_id):
        row = self.get(config_id)
        try:
            return self._read_version(config_id, row)
        except AppError:
            latest = self.get(config_id)
            if latest["version"] == row["version"]:
                raise
        return self._read_version(config_id, latest)

    def _read_version(self, config_id, row):
        path = self._version_path(config_id, row["version"])
        try:
            if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink() or not path.is_file():
                raise OSError()
            with path.open("rb") as stream:
                content = stream.read(row["size"] + 1)
            if len(content) != row["size"] or hashlib.sha256(content).hexdigest() != row["sha256"]:
                raise OSError()
            return content
        except OSError:
            raise AppError(503, "版本文件不可用或完整性检查失败") from None

    def _writable(self):
        if self.failed or not self.ready:
            raise AppError(503, "存储存在未完成操作，请检查磁盘和权限后重启管理端恢复")

    def _version_path(self, config_id, version):
        return self.private / str(uuid.UUID(config_id)) / "versions" / f"{int(version)}.yaml"

    def _token_path(self, token):
        if not TOKEN.fullmatch(token):
            raise RuntimeError("存储中的 Token 格式损坏")
        return self.published / f"{token}.yaml"

    def _new_token(self, con):
        for _ in range(8):
            token = secrets.token_hex(32)
            if not con.execute("SELECT 1 FROM configs WHERE token = ? UNION SELECT 1 FROM operations WHERE old_token = ?", (token, token)).fetchone() and not self._token_path(token).exists():
                return token
        raise AppError(503, "暂时无法生成唯一订阅凭据，请重试")

    @contextmanager
    def _version_directory(self, config_id, *, create=False):
        # Pin each directory so a later path lookup cannot redirect a version write.
        with ExitStack() as stack:
            try:
                parent = stack.enter_context(open_directory(self.private))
                for name in (str(uuid.UUID(config_id)), "versions"):
                    if create:
                        os.mkdir(name, 0o700, dir_fd=parent)
                        os.fsync(parent)
                    parent = stack.enter_context(open_directory(name, parent))
                # Opening the final directory read-only does not check search permission.
                os.stat(".", dir_fd=parent)
            except OSError as exc:
                if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EEXIST, errno.EACCES, errno.EPERM}:
                    raise AppError(503, "私有版本目录异常，请检查挂载和目录权限，必要时从备份离线恢复") from None
                raise
            yield parent

    def _current_source(self, row):
        source = self._version_path(row["id"], row["version"])
        try:
            if version_matches(source, row):
                return source
        except OSError:
            pass
        raise CurrentVersionError(row["id"], row["version"])

    def _require_current(self, row):
        # Refuse before committing an intent that _finish could not publish;
        # otherwise the whole store stops accepting writes, including repairs.
        try:
            self._current_source(row)
        except CurrentVersionError:
            raise AppError(409, "当前版本文件缺失或校验失败，请先上传原文、新版本或从历史版本修复",
                           code="current_invalid") from None

    def _publish(self, row):
        source = self._current_source(row)
        destination = self._token_path(row["token"])
        try:
            intact = not destination.is_symlink() and destination.is_file() and digest(destination) == row["sha256"]
        except OSError:
            intact = False
        if not intact:
            with open_directory(self.published) as directory:
                atomic_copy_into(source, directory, destination.name, 0o644)
        elif (destination.stat().st_mode & 0o7777) != 0o644:
            os.chmod(destination, 0o644)

    def _withdraw(self, token):
        publication = self._token_path(token)
        publication.unlink(missing_ok=True)
        sync_dir(self.published)
        # During upgrade the intent still identifies this token. Retire its old
        # copy durably before _finish drops that evidence from SQLite.
        legacy = self.root / "published"
        if legacy.exists():
            with open_directory(legacy) as directory:
                with suppress(FileNotFoundError):
                    os.unlink(publication.name, dir_fd=directory)
                os.fsync(directory)

    def _finish(self, config_id):
        with self.db.connect() as con:
            row = self._row(con, config_id)
            op = con.execute("SELECT * FROM operations WHERE config_id = ?", (config_id,)).fetchone()
        if op and op["old_token"] and op["old_token"] != row["token"]:
            self._withdraw(op["old_token"])
            self.edge.enqueue(op["old_token"])
        if row["status"] == "deleting":
            self._withdraw(row["token"])
            self.edge.enqueue(row["token"])
            directory = self.private / config_id
            if directory.exists():
                shutil.rmtree(directory)
                sync_dir(self.private)
            with self.witness.transaction(self.db) as con:
                con.execute("DELETE FROM configs WHERE id = ?", (config_id,))
            return
        if row["enabled"]:
            self._publish(row)
        else:
            self._withdraw(row["token"])
        self._prune(config_id)
        with self.db.connect() as con:
            con.execute("UPDATE configs SET status = 'ready' WHERE id = ?", (config_id,))
            con.execute("DELETE FROM operations WHERE config_id = ?", (config_id,))

    def _prune(self, config_id):
        with self._version_directory(config_id) as directory:
            with self.db.connect() as con:
                rows = con.execute("SELECT version FROM versions WHERE config_id = ? ORDER BY version DESC", (config_id,)).fetchall()
                retain = self.settings.history_versions + 1
                keep = {f'{r["version"]}.yaml' for r in rows[:retain]}
                for row in rows[retain:]:
                    con.execute("DELETE FROM versions WHERE config_id = ? AND version = ?", (config_id, row["version"]))
            for name in os.listdir(directory):
                if name in keep:
                    continue
                mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
                if stat.S_ISREG(mode):
                    os.unlink(name, dir_fd=directory)
                else:
                    self._quarantine(self.private / config_id / "versions" / name, directory)
            os.fsync(directory)

    def _inspect_recovery(self, con):
        """Read all evidence before replaying any operation or removing files."""
        mismatch = "数据库可能比磁盘上的配置旧，或版本与发布凭据不一致。已停止启动，请从加密备份恢复或人工核查。"
        invalid = con.execute("""
            SELECT 1 FROM configs c
            LEFT JOIN versions v ON v.config_id = c.id AND v.version = c.version
            WHERE v.version IS NULL OR v.size != c.size OR v.sha256 != c.sha256
               OR EXISTS (SELECT 1 FROM versions n WHERE n.config_id = c.id AND n.version > c.version)
            LIMIT 1
        """).fetchone()
        if invalid:
            raise MissingDatabase(mismatch)
        known = {row[0] for row in con.execute("SELECT token FROM configs UNION SELECT old_token FROM operations")}
        legacy = self.root / "published"
        for path in chain(self.published.iterdir(), legacy.iterdir() if legacy.exists() else ()):
            if path.name.startswith(".pending-"):
                continue
            if path.suffix != ".yaml" or not TOKEN.fullmatch(path.stem):
                raise MissingDatabase("公开目录含有未识别的文件，已停止启动，请核对发布目录挂载。")
            if path.stem not in known:
                raise MissingDatabase(mismatch)
        uncommitted = []
        for row in con.execute("SELECT id, version, status FROM configs"):
            directory = self._version_path(row["id"], row["version"]).parent
            if directory.is_symlink() or directory.parent.is_symlink():
                raise MissingDatabase(mismatch)
            if row["status"] == "deleting" and not directory.exists():
                continue
            if not directory.is_dir():
                raise MissingDatabase(mismatch)
            for path in directory.iterdir():
                if path.suffix == ".yaml" and re.fullmatch(r"[0-9]+", path.stem):
                    version = int(path.stem)
                    if version > row["version"]:
                        if path.name != f'{row["version"] + 1}.yaml':
                            raise MissingDatabase(mismatch)
                        uncommitted.append(path)
        return uncommitted

    def _quarantine(self, path, parent_fd=None):
        quarantine = self.root / "quarantine"
        if quarantine.is_symlink():
            raise OSError("隔离目录异常")
        quarantine.mkdir(mode=0o700, exist_ok=True)
        dest = Path(tempfile.mkdtemp(prefix=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-"), dir=quarantine))
        target = dest / path.relative_to(self.private)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.rename(path if parent_fd is None else path.name, target, src_dir_fd=parent_fd)
        for directory in target.parents:
            sync_dir(directory)
            if directory == self.root:
                break
        if parent_fd is None:
            sync_dir(path.parent)
        else:
            os.fsync(parent_fd)

    def recover(self):
        with self.lock:
            self.ready = False
            with self.db.connect() as con:
                first_use = not (self.witness.path.exists() or self.witness.path.is_symlink())
                if not first_use:
                    self.witness.reconcile(con)
                uncommitted = self._inspect_recovery(con)
                ids = [r[0] for r in con.execute("SELECT config_id FROM operations")]
                if first_use:
                    self.witness.reconcile(con)
            for path in uncommitted:
                self._quarantine(path)
            for config_id in ids:
                self._finish(config_id)
            with self.db.connect() as con:
                rows = [dict(r) for r in con.execute("SELECT * FROM configs")]
            expected = {f'{r["token"]}.yaml' for r in rows if r["enabled"]}
            # Remove revoked/orphan files before repairing active publications.
            for file in self.published.iterdir():
                if file.name not in expected or file.is_symlink():
                    file.unlink()
            sync_dir(self.published)
            for row in rows:
                if row["enabled"]:
                    self._publish(row)
                else:
                    self._current_source(row)
                self._prune(row["id"])
            known = {r["id"] for r in rows}
            isolated = len(uncommitted)
            for directory in self.private.iterdir():
                if directory.name == ".incoming":
                    for file in directory.iterdir():
                        file.unlink()
                elif directory.name not in known:
                    self._quarantine(directory)
                    sync_dir(self.root)
                    isolated += 1
            if isolated:
                log.warning("private_entries_quarantined count=%d", isolated)
            legacy = self.root / "published"
            if legacy.exists():
                with open_directory(legacy) as fd:
                    names = os.listdir(fd)
                    for name in names:
                        os.unlink(name, dir_fd=fd)
                    os.fsync(fd)
                legacy.rmdir()
                sync_dir(self.root)
                log.info("legacy_publications_removed count=%d", len(names))
            self.failed = False
            self.ready = True

    def _complete(self, config_id):
        try:
            self._finish(config_id)
        except (OSError, sqlite3.Error, AppError):
            self.failed = True
            log.error("storage_operation_pending config_id=%s", config_id)
            raise AppError(503, "操作未完成，请检查磁盘和权限后重启管理端恢复") from None

    def create(self, source: Path, filename: str, name: str, description=""):
        name = display_name(name)
        config_id, stamp = str(uuid.uuid4()), now()
        with self.lock:
            self._writable()
            try:
                with self.witness.transaction(self.db) as con:
                    if con.execute("SELECT 1 FROM configs WHERE name = ?", (name,)).fetchone():
                        raise AppError(409, "显示名称已存在，请修改名称")
                    token = self._new_token(con)
                    with self._version_directory(config_id, create=True) as directory:
                        atomic_copy_into(source, directory, "1.yaml", 0o600)
                    size, sha = source.stat().st_size, digest(source)
                    con.execute("INSERT INTO configs VALUES (?, ?, ?, ?, ?, ?, 1, ?, 1, 'pending', ?, ?)", (config_id, name, description, filename, size, sha, token, stamp, stamp))
                    con.execute("INSERT INTO versions (config_id,version,filename,size,sha256,created_at) VALUES (?, 1, ?, ?, ?, ?)", (config_id, filename, size, sha, stamp))
                    con.execute("INSERT INTO operations VALUES (?, NULL)", (config_id,))
            except (OSError, sqlite3.Error):
                self.failed = True
                raise AppError(503, "存储写入失败，请检查磁盘和权限后重启管理端") from None
            self._complete(config_id)
            return self.get(config_id)

    def _repair_current(self, con, row, directory, source, same_content):
        current = self._version_path(row["id"], row["version"])

        def try_candidates(out):
            if same_content:
                yield copy_matching_version(source, None, row, out)
            if row["enabled"]:
                with ExitStack() as stack:
                    try:
                        public = stack.enter_context(open_directory(self.published))
                    except OSError:
                        result = None
                    else:
                        result = copy_matching_version(self._token_path(row["token"]).name, public, row, out)
                yield result
            versions = con.execute(
                "SELECT version FROM versions WHERE config_id=? AND version<? AND size=? AND sha256=? ORDER BY version DESC",
                (row["id"], row["version"], row["size"], row["sha256"]),
            )
            for version, in versions:
                yield copy_matching_version(f"{version}.yaml", directory, row, out)

        def preserve_damaged_entry():
            try:
                os.stat(current.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return
            self._quarantine(current, directory)

        with atomic_output(directory, current.name, 0o600, before_replace=preserve_damaged_entry) as out:
            unreadable = False
            for matched in try_candidates(out):
                if matched:
                    break
                if matched is None:
                    unreadable = True
            else:
                if unreadable:
                    raise AppError(503, "暂时无法读取修复副本，请检查目录权限和磁盘后重试，或补传当前版本原文")
                raise AppError(409, f"无法修复需要保留的版本 {row['version']}，请上传该版本的原始文件或从备份离线恢复",
                               code="current_invalid")

    def replace(self, config_id, source: Path, filename: str, source_version=None, *, expected_current_version=None):
        with self.lock:
            self._writable()
            try:
                with self.db.connect() as con:
                    row = self._row(con, config_id)
                    if expected_current_version is not None:
                        self.check_revision(row, "version", expected_current_version)
                    with self._version_directory(config_id) as directory:
                        try:
                            sha = digest(source)
                        except OSError:
                            raise AppError(503, "暂时无法读取提交的文件，请检查权限和磁盘后重试") from None
                        same_content = sha == row["sha256"]
                        try:
                            self._current_source(row)
                        except CurrentVersionError:
                            # Until commit, recovery still needs the current version even with zero history.
                            if same_content or self.settings.history_versions:
                                self._repair_current(con, row, directory, source, same_content)
                        else:
                            if same_content:
                                message = "文件内容相同，未生成新版本" if source_version is None else "所选版本与当前版本内容相同，无需回滚"
                                if row["enabled"]:
                                    self._publish(row)
                                raise AppError(409, message, code="unchanged", current=self._view(row))
                        version, stamp = row["version"] + 1, next_update(row["updated_at"])
                        atomic_copy_into(source, directory, f"{version}.yaml", 0o600)
                    size = source.stat().st_size
                    con.execute("INSERT INTO versions (config_id,version,filename,size,sha256,created_at,source_version) VALUES (?, ?, ?, ?, ?, ?, ?)", (config_id, version, filename, size, sha, stamp, source_version))
                    con.execute("UPDATE configs SET filename=?, size=?, sha256=?, version=?, updated_at=?, status='pending' WHERE id=?", (filename, size, sha, version, stamp, config_id))
                    con.execute("INSERT INTO operations VALUES (?, NULL)", (config_id,))
            except (OSError, sqlite3.Error):
                self.failed = True
                raise AppError(503, "存储写入失败，请检查磁盘和权限后重启管理端") from None
            self._complete(config_id)
            return self.get(config_id)

    def change(self, config_id, action, expected_updated_at=None):
        with self.lock:
            self._writable()
            try:
                with self.witness.transaction(self.db) as con:
                    row = self._row(con, config_id)
                    if expected_updated_at is not None:
                        self.check_revision(row, "updated_at", expected_updated_at)
                    enabled = action == "enable" if action in {"enable", "disable"} else row["enabled"]
                    if action in {"enable", "rotate-token"}:
                        with self._version_directory(config_id):
                            if enabled:
                                self._require_current(row)
                    token = self._new_token(con) if action == "rotate-token" else row["token"]
                    state = "deleting" if action == "delete" else "pending"
                    con.execute("UPDATE configs SET token=?, enabled=?, status=?, updated_at=? WHERE id=?", (token, int(enabled), state, next_update(row["updated_at"]), config_id))
                    con.execute("INSERT INTO operations VALUES (?, ?)", (config_id, row["token"] if action == "rotate-token" else None))
            except (OSError, sqlite3.Error):
                self.failed = True
                raise AppError(503, "数据库写入失败，请重启管理端恢复") from None
            self._complete(config_id)
            return None if action == "delete" else self.get(config_id)

    def rename(self, config_id, name=None, description=None, expected_updated_at=None):
        with self.lock:
            self._writable()
            try:
                with self.db.connect() as con:
                    row = self._row(con, config_id)
                    if expected_updated_at is not None:
                        self.check_revision(row, "updated_at", expected_updated_at)
                    con.execute("UPDATE configs SET name=?, description=?, updated_at=? WHERE id=?", (display_name(name) if name is not None else row["name"], description if description is not None else row["description"], next_update(row["updated_at"]), config_id))
            except sqlite3.IntegrityError:
                raise AppError(409, "显示名称已存在，请修改名称") from None
            except sqlite3.Error:
                self.failed = True
                raise AppError(503, "数据库写入失败，请重启管理端恢复") from None
            return self.get(config_id)

    def versions(self, config_id):
        with self.db.connect() as con:
            con.execute("BEGIN")
            current = self._row(con, config_id)
            return [dict(r) | {"is_current": r["version"] == current["version"]} for r in con.execute("SELECT * FROM versions WHERE config_id=? ORDER BY version DESC", (config_id,))]

    def historical(self, config_id, version):
        with self.lock, self.db.connect() as con:
            self._row(con, config_id)
            row = con.execute("SELECT * FROM versions WHERE config_id=? AND version=?", (config_id, version)).fetchone()
            if row is None:
                raise AppError(404, "版本不存在或已清理")
            path = self._version_path(config_id, version)
            try:
                if not version_matches(path, row):
                    raise OSError()
                return path, dict(row)
            except OSError:
                raise AppError(503, "历史文件完整性检查失败") from None

    def version_preview(self, config_id, version):
        with self.db.connect() as con:
            row = con.execute("SELECT version,size,sha256 FROM versions WHERE config_id=? AND version=?", (config_id, version)).fetchone()
        if row is None:
            raise AppError(404, "版本不存在或已清理")
        return self._read_version(config_id, row)

    def rollback(self, config_id, version, expected):
        with self.lock:
            self._writable()
            current = self.get(config_id)
            if current["version"] != expected:
                raise AppError(409, "配置已在其他页面修改，请刷新后重试", code="stale", current=current)
            if version == current["version"]:
                raise AppError(409, "当前版本已变化或目标就是当前版本，请刷新")
            with self._version_directory(config_id):
                path, row = self.historical(config_id, version)
            return self.replace(config_id, path, row["filename"], version)
