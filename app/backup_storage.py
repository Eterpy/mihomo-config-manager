"""Bind a deployment to its backup directory, independently of its pathname."""
from contextlib import closing
import fcntl
import hashlib
import os
import sqlite3
import stat
import sys
import uuid

from .database import validate_schema
from .errors import AppError
from .services import atomic_output, open_directory
from .witness import HASH


MARKER = '.backup-storage-id'


class ArchiveDirectoryUnavailable(AppError):
    def __init__(self, detail='备份存储不可用，请检查原备份盘的挂载、权限和磁盘后重试'):
        super().__init__(503, detail)


def read_id(directory):
    try:
        fd = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raw = os.read(fd, 38)
            try:
                value = uuid.UUID(raw.decode('ascii').rstrip('\n'))
            except (ValueError, UnicodeError):
                pass
            else:
                if value.version == 4 and raw == (str(value) + '\n').encode('ascii'):
                    return str(value)
        raise ArchiveDirectoryUnavailable('备份存储标识损坏，请核查原备份盘和部署数据')
    finally:
        os.close(fd)


def write_id(directory, identity):
    with atomic_output(directory, MARKER, 0o600) as output:
        output.write((identity + '\n').encode('ascii'))


def matches_legacy_archive(con, directory):
    rows = con.execute("SELECT id,size,sha256 FROM backup_jobs WHERE size>0 AND sha256 IS NOT NULL")
    for ident, size, sha in rows:
        try:
            if str(uuid.UUID(ident)) != ident or not HASH.fullmatch(sha):
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        name = ident + '.mcmbackup'
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or before.st_size != size:
                    continue
                with os.fdopen(fd, 'rb', closefd=False) as stream:
                    actual = hashlib.file_digest(stream, 'sha256').hexdigest()
                after = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if actual == sha and os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns:
                    return True
            finally:
                os.close(fd)
        except OSError:
            continue
    return False


class BackupStorage:
    def __init__(self, data):
        self.root = data / 'backups'
        self.db_dir = data / 'db'
        self.identity = None

    def _check_path(self, volume):
        if not os.path.samestat(os.fstat(volume), self.root.lstat()):
            raise ArchiveDirectoryUnavailable()

    def bind(self, con, *, confirmed_directory=None):
        """Called under the deployment writer lock, and the service's archive lock when live."""
        with open_directory(self.db_dir) as db_dir:
            expected = read_id(db_dir)
            has_jobs = con.execute('SELECT 1 FROM backup_jobs LIMIT 1').fetchone() is not None
            if expected is None and not has_jobs and not self.root.exists():
                self.root.mkdir(mode=0o700)
                with open_directory(self.root.parent) as parent:
                    os.fsync(parent)
            with open_directory(self.root) as volume:
                if confirmed_directory is not None and not os.path.samestat(os.fstat(confirmed_directory), os.fstat(volume)):
                    raise ArchiveDirectoryUnavailable('确认期间备份目录发生变化，请重新核实挂载')
                # Two deployments can point at the same as-yet unlabelled directory.
                fcntl.flock(volume, fcntl.LOCK_EX | fcntl.LOCK_NB)
                label = read_id(volume)
                if expected and label and expected != label:
                    raise ArchiveDirectoryUnavailable('备份存储标识冲突，请接回原备份盘')
                if expected is None or label is None:
                    if confirmed_directory is None:
                        single = expected is not None or label is not None
                        if single or (has_jobs and not matches_legacy_archive(con, volume)):
                            raise ArchiveDirectoryUnavailable('请确认原备份盘已挂载，并按运维指南执行备份存储绑定')
                    identity = expected or label or str(uuid.uuid4())
                    self._check_path(volume)
                    if label is None:
                        write_id(volume, identity)
                    self._check_path(volume)
                    if expected is None:
                        write_id(db_dir, identity)
                else:
                    identity = expected
                self._check_path(volume)
                self.identity = identity

    def verify(self, volume):
        self._check_path(volume)
        with open_directory(self.db_dir) as db_dir:
            if not self.identity or read_id(db_dir) != self.identity or read_id(volume) != self.identity:
                raise ArchiveDirectoryUnavailable('备份存储标识不匹配，请检查挂载并接回原备份盘')


def main():
    from .settings import Settings
    data = Settings.from_env().data_dir
    if not sys.stdin.isatty():
        raise SystemExit('请在交互终端确认备份存储')
    storage = BackupStorage(data)
    try:
        with open_directory(storage.db_dir) as db_dir:
            fd = os.open('.writer.lock', os.O_RDWR | os.O_NOFOLLOW, dir_fd=db_dir)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with open_directory(storage.root) as presented:
                    print(f'请核实 {storage.root} 为原备份存储。输入 BIND 确认绑定：', flush=True)
                    if input() != 'BIND':
                        raise SystemExit('已取消')
                    path = storage.db_dir / 'manager.sqlite3'
                    if path.is_symlink():
                        raise ValueError('database')
                    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as con:
                        validate_schema(con)
                        storage.bind(con, confirmed_directory=presented)
            finally:
                os.close(fd)
    except BlockingIOError:
        raise SystemExit('维护锁被占用，请先停止 admin') from None
    except AppError as exc:
        raise SystemExit(exc.message) from None
    except (OSError, ValueError, sqlite3.Error):
        raise SystemExit('绑定失败，请核实数据库、原备份盘及权限') from None
    print('备份存储已绑定')


if __name__ == '__main__':
    main()
