"""Versioned authenticated archives. Never parse unauthenticated plaintext."""
import concurrent.futures
import errno
from collections import defaultdict
from contextlib import ExitStack, closing, contextmanager, suppress
import gzip
import hashlib
import io
import json
import logging
import os
import secrets
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import threading
import uuid
from pathlib import Path
from datetime import datetime, timezone

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from .errors import AppError
from .backup_storage import ArchiveDirectoryUnavailable, BackupStorage
from .database import validate_schema
from .services import digest, now, open_directory
from .witness import HASH

MAGIC = b'MCMBAK01'
HEADER = 36
CHUNK = 65536
ARCHIVE_OVERHEAD = 16 * 1024**2


class ArchiveLimit(ValueError):
    pass


class ArchiveFormat(ValueError):
    pass


class SchemaMismatch(ValueError):
    pass


class BackupFailure(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def tar_bytes(sizes):
    blocks = 2 + sum(1 + (size + 511) // 512 for size in sizes)
    return ((blocks + 19) // 20) * 10240


def key(password, salt):
    return Scrypt(salt=salt, length=32, n=2**16, r=8, p=2).derive(password.encode('utf-8'))


def open_at(directory, name, mode):
    def opener(path, flags):
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    return open(name, mode, opener=opener)


class HashingStream:
    """Count and hash bytes as they pass through a sequential reader or writer."""
    def __init__(self, stream):
        self.stream = stream
        self.size = 0
        self.sha256 = hashlib.sha256()

    def _record(self, block):
        self.size += len(block)
        self.sha256.update(block)

    def read(self, size):
        block = self.stream.read(size)
        self._record(block)
        return block

    def write(self, block):
        if self.stream.write(block) != len(block):
            raise OSError('short archive write')
        self._record(block)
        return len(block)

    def result(self):
        return self.size, self.sha256.hexdigest()


def encrypt(source, destination, password, limit, directory=None):
    """Return (size, SHA-256) for the compressed input and the complete archive."""
    header = MAGIC + secrets.token_bytes(16) + secrets.token_bytes(12)
    ctx = Cipher(algorithms.AES(key(password, header[8:24])), modes.GCM(header[24:])).encryptor()
    ctx.authenticate_additional_data(header)
    with open_at(directory, source, 'rb') as src, open_at(directory, destination, 'xb') as out:
        compressed, encrypted = HashingStream(src), HashingStream(out)
        encrypted.write(header)
        while block := compressed.read(CHUNK):
            encrypted.write(ctx.update(block))
            if encrypted.size + 16 > limit:
                raise BackupFailure('quota_exceeded')
        encrypted.write(ctx.finalize() + ctx.tag)
        out.flush()
        os.fsync(out.fileno())
    return compressed.result(), encrypted.result()


def decrypt(source, destination, password, limit):
    with open(source, 'rb') as src, open(destination, 'xb') as out:
        os.chmod(destination, 0o600)
        size = os.fstat(src.fileno()).st_size
        if size < HEADER + 16:
            raise ArchiveFormat('format')
        if size > limit + ARCHIVE_OVERHEAD:
            raise ArchiveLimit('size')
        header = src.read(HEADER)
        if header[:8] != MAGIC:
            raise ArchiveFormat('format')
        src.seek(-16, 2)
        tag = src.read(16)
        src.seek(HEADER)
        ctx = Cipher(algorithms.AES(key(password, header[8:24])), modes.GCM(header[24:], tag)).decryptor()
        ctx.authenticate_additional_data(header)
        remaining = size - HEADER - 16
        while remaining:
            block = src.read(min(CHUNK, remaining))
            if not block:
                raise ValueError('truncated')
            remaining -= len(block)
            out.write(ctx.update(block))
        out.write(ctx.finalize())


class RegularTarInfo(tarfile.TarInfo):
    def _proc_member(self, tarfile_object):
        # Reject extension records before tarfile allocates their payload.
        if self.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or self.size < 0:
            raise ValueError('unsupported tar member')
        return super()._proc_member(tarfile_object)


class BoundedReader:
    """Bound gzip expansion and tar metadata allocation before tarfile parses it."""
    def __init__(self, stream, limit):
        self.stream, self.remaining = stream, limit

    def read(self, size=-1):
        if size < 0 or size > 16 * 1024 * 1024:
            raise ValueError('archive metadata size')
        data = self.stream.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ArchiveLimit('archive expansion')
        return data


def unpack_verified(archive, password, destination, limit=1024**3):
    """Destination must be a fresh private directory. No extractall, links or SQL execution."""
    destination = Path(destination)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    return unpack_into_empty_directory(archive, password, destination, limit)


def unpack_into_empty_directory(archive, password, destination, limit):
    """Only use with a private directory exclusively created by this caller."""
    if destination.is_symlink() or any(destination.iterdir()):
        raise FileExistsError("restore destination occupied")
    with tempfile.TemporaryDirectory(dir=destination) as work:
        compressed = Path(work) / 'authenticated.tar.gz'
        decrypt(archive, compressed, password, limit)
        seen, total = set(), 0
        with gzip.open(compressed, 'rb') as zipped, tarfile.open(fileobj=BoundedReader(zipped, limit + 128 * 1024 * 1024), mode='r|', tarinfo=RegularTarInfo) as tar:
            for entry in tar:
                name = entry.name
                parts = name.split('/')
                valid = name in {'manifest.json', 'db/manager.sqlite3'}
                if len(parts) == 4 and parts[0] == 'private' and parts[2] == 'versions':
                    try:
                        valid = str(uuid.UUID(parts[1])) == parts[1] and parts[3] == f'{int(parts[3][:-5])}.yaml' and int(parts[3][:-5]) > 0
                    except (ValueError, IndexError):
                        valid = False
                if not valid or not entry.isfile() or name in seen or entry.size < 0:
                    raise ValueError('entry')
                seen.add(name)
                total += entry.size
                if total > limit or len(seen) > 100000 or (name == 'manifest.json' and entry.size > 16 * 1024 * 1024):
                    raise ArchiveLimit('expanded size')
                target = destination / name
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tar.extractfile(entry) as src, target.open('xb') as out:
                    shutil.copyfileobj(src, out, CHUNK)
                target.chmod(0o600)
    manifest = json.loads((destination / 'manifest.json').read_text())
    stamp = manifest.get('created_at')
    if not isinstance(stamp, str) or len(stamp) > 40 or datetime.fromisoformat(stamp).tzinfo is None:
        raise ValueError('timestamp')
    if manifest.get('format') != 1 or set(manifest['files']) != seen - {'manifest.json'}:
        raise ValueError('manifest')
    db_name = 'db/manager.sqlite3'
    for name, meta in manifest['files'].items():
        path = destination / name
        if path.stat().st_size != meta['size'] or digest(path) != meta['sha256']:
            raise ValueError('digest')
    expected, counts = snapshot_versions(destination / db_name)
    versions = dict(manifest['files'])
    del versions[db_name]
    if versions != expected:
        raise ValueError('manifest files')
    return {**counts, 'created_at': stamp}


def strip_snapshot_statistics(db):
    # Only modify the private copy, after recognizing every schema object.
    with closing(sqlite3.connect(db)) as con:
        con.execute('PRAGMA trusted_schema=OFF')
        statistics = validate_schema(con)
        if statistics:
            con.execute('PRAGMA journal_mode=DELETE')
            with con:
                for table in statistics:
                    con.execute(f'DROP TABLE {table}')


def snapshot_versions(db, *, allow_statistics=True):
    """Derive the complete version manifest from the standalone database image."""
    with closing(sqlite3.connect(f'{db.resolve().as_uri()}?mode=ro&immutable=1', uri=True)) as con:
        con.execute('PRAGMA trusted_schema=OFF')
        try:
            validate_schema(con, allow_statistics=allow_statistics)
        except ValueError:
            raise SchemaMismatch('schema') from None
        if con.execute('PRAGMA user_version').fetchone()[0] != 2:
            raise SchemaMismatch('schema')
        if con.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or con.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('database')
        if con.execute('SELECT 1 FROM operations LIMIT 1').fetchone():
            raise ValueError('pending')
        files = {}
        latest = {}
        for cid, version, size, sha in con.execute('SELECT config_id,version,size,sha256 FROM versions ORDER BY config_id,version'):
            if type(version) is not int or version < 1 or type(size) is not int or size < 0 or not HASH.fullmatch(sha):
                raise ValueError('version')
            files[f'private/{cid}/versions/{version}.yaml'] = {'size': size, 'sha256': sha}
            latest[cid] = (version, size, sha)
        configs = con.execute('SELECT id,token,status,version,size,sha256,enabled FROM configs')
        tokens = set()
        for cid, token, status, current, size, sha, enabled in configs:
            if status != 'ready' or str(uuid.UUID(cid)) != cid or not HASH.fullmatch(token) or token in tokens or enabled not in (0, 1):
                raise ValueError('config')
            tokens.add(token)
            if latest.get(cid) != (current, size, sha):
                raise ValueError('current')
    return files, {'configs': len(tokens), 'versions': len(files)}


def archive_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def recoverable_archive(row):
    return (row['status'] == 'failed' and row['error_code'] in {'archive_missing', 'archive_corrupt'}
            and type(row['size']) is int and row['size'] >= HEADER + 16
            and isinstance(row['sha256'], str) and HASH.fullmatch(row['sha256']) is not None)


def archive_bytes(files):
    return sum(info.st_size for info in files.values() if stat.S_ISREG(info.st_mode))


class ArchiveVerification:
    """Share a successful digest check among requests for the same opened file."""
    def __init__(self):
        self.lock = threading.Lock()
        self.verified = None

    def matches(self, archive, expected):
        with self.lock:
            identity = archive_identity(os.fstat(archive.fileno()))
            key = (identity, expected)
            if self.verified == key:
                return True
            actual = hashlib.file_digest(archive, 'sha256').hexdigest()
            after = os.fstat(archive.fileno())
            if identity != archive_identity(after):
                # Deleting an open archive changes ctime but leaves the descriptor usable.
                if after.st_nlink:
                    raise AppError(409, '备份归档在校验期间发生变化，请重新下载')
                return actual == expected
            if actual != expected:
                return False
            self.verified = key
            return True


class Backups:
    def __init__(self, store):
        self.store = store
        self.storage = BackupStorage(store.root)
        self.root = self.storage.root
        self.gate = threading.Lock()
        self.stopping = threading.Event()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        with store.db.connect() as con:
            self._interrupted_jobs = con.execute("SELECT id FROM backup_jobs WHERE status NOT IN ('ready','failed')").fetchall()
        self.archive_lock = threading.RLock()
        self.archive_checks = defaultdict(ArchiveVerification)
        self._startup_cleanup_pending = True
        self._active_job = None
        try:
            self.list()
        except ArchiveDirectoryUnavailable:
            logging.getLogger('mcm.storage').warning("backup_directory_unavailable")

    @contextmanager
    def _archive_directory(self):
        # Callers hold archive_lock. A temporarily absent mount can return after startup.
        with ExitStack() as stack:
            try:
                if self.storage.identity is None:
                    with self.store.db.connect() as con:
                        self.storage.bind(con)
                directory = stack.enter_context(open_directory(self.root))
            except OSError:
                self._startup_cleanup_pending = True
                raise ArchiveDirectoryUnavailable() from None
            self._verify_volume(directory)
            if self._startup_cleanup_pending:
                try:
                    os.fchmod(directory, 0o700)
                    self._clean_interrupted_work(directory)
                except OSError:
                    raise ArchiveDirectoryUnavailable() from None
                self._startup_cleanup_pending = False
            yield directory
            self._verify_volume(directory)

    def _verify_volume(self, directory):
        try:
            self.storage.verify(directory)
        except ArchiveDirectoryUnavailable:
            self._startup_cleanup_pending = True
            raise
        except OSError:
            self._startup_cleanup_pending = True
            raise ArchiveDirectoryUnavailable() from None

    def _clean_interrupted_work(self, directory):
        for name in os.listdir(directory):
            try:
                mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode):
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=directory)
            elif name.startswith('.work-') and stat.S_ISDIR(mode):
                ident = name.removeprefix('.work-')
                if ident == self._active_job:
                    continue
                try:
                    self._remove_work(directory, ident)
                except OSError:
                    # A registered job can be deleted again after its permissions are repaired.
                    with self.store.db.connect() as con:
                        if not con.execute('SELECT 1 FROM backup_jobs WHERE id=?', (ident,)).fetchone():
                            raise
                    logging.getLogger('mcm.storage').warning("backup_work_cleanup_failed job_id=%s", ident)
        if self._interrupted_jobs:
            with self.store.db.connect() as con:
                con.executemany("UPDATE backup_jobs SET status='failed',error_code='interrupted' "
                                "WHERE id=? AND status NOT IN ('ready','failed')", self._interrupted_jobs)
                self._verify_volume(directory)
            self._interrupted_jobs.clear()

    @staticmethod
    def _remove_work(directory, ident):
        name = '.work-' + ident
        try:
            mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        except FileNotFoundError:
            return
        if stat.S_ISDIR(mode):
            shutil.rmtree(name, dir_fd=directory)
        else:
            os.unlink(name, dir_fd=directory)

    @staticmethod
    def check_size(size, limit):
        if size > limit:
            raise ArchiveLimit('size')

    def close(self):
        self.stopping.set()
        self.pool.shutdown(wait=True)

    @staticmethod
    def unregistered_id(path):
        return 'file-' + hashlib.sha256(os.fsencode(path.name)).hexdigest()

    @staticmethod
    def archive_stats(directory):
        # A partial scan must never drive quota accounting or a terminal job update.
        files = {}
        try:
            os.stat('.', dir_fd=directory)
            for name in os.listdir(directory):
                if name.endswith('.mcmbackup'):
                    with suppress(FileNotFoundError):
                        files[name] = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except OSError:
            raise ArchiveDirectoryUnavailable() from None
        return files

    def list(self):
        with self.archive_lock, self.store.db.connect() as con, self._archive_directory() as directory:
            files = self.archive_stats(directory)
            used = archive_bytes(files)
            items = [dict(r) for r in con.execute('SELECT * FROM backup_jobs ORDER BY created_at DESC')]
            for item in items:
                info = files.pop(item['id'] + '.mcmbackup', None)
                if item['status'] != 'ready':
                    if (recoverable_archive(item) and info is not None and stat.S_ISREG(info.st_mode)
                            and info.st_size == item['size']):
                        item['can_reverify'] = True
                    continue
                code = None
                if info is None:
                    code = 'archive_missing'
                elif not stat.S_ISREG(info.st_mode) or info.st_size != item['size']:
                    code = 'archive_corrupt'
                if code:
                    con.execute("UPDATE backup_jobs SET status='failed', error_code=? WHERE id=?", (code, item['id']))
                    item.update(status='failed', error_code=code)
                    self.archive_checks.pop(item['id'], None)
            for name, info in files.items():
                if not stat.S_ISREG(info.st_mode):
                    continue
                items.append({'id': self.unregistered_id(self.root / name), 'filename': name, 'status': 'unregistered',
                              'created_at': datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
                              'size': info.st_size, 'sha256': None, 'error_code': None})
            return {'items': items, 'used_bytes': used, 'quota_bytes': self.store.settings.backup_quota_bytes,
                    'max_bytes': self.store.settings.backup_max_bytes}

    def get(self, ident):
        with self.store.db.connect() as con:
            row = con.execute('SELECT * FROM backup_jobs WHERE id=?', (ident,)).fetchone()
        if row is None:
            raise AppError(404, '备份不存在')
        return dict(row)

    def update(self, ident, state, *, volume=None, verified_file=None, **values):
        with self.store.db.connect() as con:
            con.execute('UPDATE backup_jobs SET status=?' + ''.join(f', {k}=?' for k in values) + ' WHERE id=?', (state, *values.values(), ident))
            if volume is not None:
                self._verify_volume(volume)
            if verified_file is not None:
                # SQLite may have waited for a writer. Recheck the published entry
                # before commit. The rename itself can change the inode's ctime.
                entry = os.stat(ident + '.mcmbackup', dir_fd=volume, follow_symlinks=False)
                if (not os.path.samestat(entry, verified_file) or entry.st_size != verified_file.st_size
                        or entry.st_mtime_ns != verified_file.st_mtime_ns):
                    raise ValueError('published archive changed')

    def create(self, password):
        self.store._writable()
        if not 16 <= len(password) <= 256:
            raise AppError(422, '密码长度必须为 16–256 个字符')
        if '\n' in password or '\r' in password:
            raise AppError(422, '备份密码必须是单行，不能包含换行或回车')
        ident = str(uuid.uuid4())
        committed = concurrent.futures.Future()

        def run_after_commit():
            nonlocal password
            if committed.result():
                try:
                    retry_code = self.run(ident, password)
                    password = None
                    if retry_code is not None:
                        self._retry_failure(ident, retry_code)
                finally:
                    self.gate.release()

        if not self.gate.acquire(blocking=False):
            raise AppError(429, '已有备份任务正在执行')
        try:
            with self.store.db.connect() as con, self.archive_lock, self._archive_directory():
                job = dict(con.execute(
                    "INSERT INTO backup_jobs(id,status,created_at) VALUES (?,'queued',?) RETURNING *",
                    (ident, now()),
                ).fetchone())
                # Refusal rolls back the insert. An accepted worker waits for the commit.
                self.pool.submit(run_after_commit)
        except BaseException:
            committed.set_result(False)
            self.gate.release()
            raise
        committed.set_result(True)
        return job

    def run(self, ident, password):
        """Return the failure code if the terminal status still needs to be persisted."""
        work_name = '.work-' + ident
        archive_name = ident + '.mcmbackup'
        volume = workspace = None
        published = False
        with ExitStack() as pins:
            try:
                with self.archive_lock, self._archive_directory() as directory:
                    volume = os.dup(directory)
                    pins.callback(os.close, volume)
                    os.mkdir(work_name, mode=0o700, dir_fd=volume)
                    workspace = pins.enter_context(open_directory(work_name, volume))
                    self._active_job = ident
                self.update(ident, 'snapshotting')
                with tempfile.NamedTemporaryFile(dir=self.store.incoming, prefix='backup-db-') as temp:
                    db = Path(temp.name)
                    self.store.snapshotting = True
                    try:
                        with self.store.lock:
                            self.store._writable()
                            quota = self._snapshot(volume, workspace, db)
                    finally:
                        self.store.snapshotting = False
                    self.update(ident, 'encrypting')
                    strip_snapshot_statistics(db)
                    before = os.fstat(temp.fileno())
                    files, _ = snapshot_versions(db, allow_statistics=False)
                    with open_at(workspace, 'snapshot/db/manager.sqlite3', 'xb') as dest:
                        reader = HashingStream(temp)
                        shutil.copyfileobj(reader, dest, CHUNK)
                    if archive_identity(before) != archive_identity(db.stat()):
                        raise ValueError('database snapshot changed')
                    files['db/manager.sqlite3'] = {'size': before.st_size, 'sha256': reader.sha256.hexdigest()}
                packed = self._pack_snapshot(workspace, files)
                compressed, encrypted = encrypt('archive.tar.gz', 'encrypted', password, quota, workspace)
                if compressed != packed:
                    raise ValueError('compressed archive changed before encryption')
                size, sha = encrypted
                self.check_size(size, self.store.settings.backup_max_bytes + ARCHIVE_OVERHEAD)
                stream = pins.enter_context(open_at(workspace, 'encrypted', 'rb'))
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    raise ValueError('encrypted archive size')
                readback = HashingStream(stream)
                while readback.read(CHUNK):
                    if readback.size > size:
                        raise ValueError('encrypted archive grew')
                if readback.result() != encrypted:
                    raise ValueError('encrypted archive digest')
                with self.archive_lock:
                    self._verify_volume(volume)
                    entry = os.stat('encrypted', dir_fd=workspace, follow_symlinks=False)
                    if archive_identity(entry) != archive_identity(info):
                        raise ValueError('encrypted archive changed before publication')
                    os.replace('encrypted', archive_name, src_dir_fd=workspace, dst_dir_fd=volume)
                    published = True
                    os.fsync(volume)
                    self._verify_volume(volume)
                    self.update(ident, 'ready', volume=volume, verified_file=info, size=size, sha256=sha)
            except Exception as exc:
                code = 'storage_error'
                if isinstance(exc, BackupFailure):
                    code = exc.code
                elif isinstance(exc, ArchiveLimit):
                    code = 'too_large'
                elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                    code = 'disk_space'
                with self.archive_lock:
                    if published:
                        try:
                            self._verify_volume(volume)
                            os.unlink(archive_name, dir_fd=volume)
                            os.fsync(volume)
                        except (OSError, ArchiveDirectoryUnavailable):
                            logging.getLogger('mcm.storage').warning("backup_cleanup_failed job_id=%s", ident)
                    try:
                        self.update(ident, 'failed', error_code=code)
                    except sqlite3.Error:
                        return code
            finally:
                password = None
                with self.archive_lock:
                    self._active_job = None
                    if workspace is not None:
                        try:
                            self._verify_volume(volume)
                            entry = os.stat(work_name, dir_fd=volume, follow_symlinks=False)
                            if os.path.samestat(entry, os.fstat(workspace)):
                                self._remove_work(volume, ident)
                                os.fsync(volume)
                        except FileNotFoundError:
                            self._startup_cleanup_pending = True
                        except (OSError, ArchiveDirectoryUnavailable):
                            self._startup_cleanup_pending = True
                            logging.getLogger('mcm.storage').warning("backup_work_cleanup_failed job_id=%s", ident)

    def _snapshot(self, volume, workspace, db):
        with self.store.db.connect() as con:
            rows = con.execute('SELECT * FROM versions ORDER BY config_id,version').fetchall()
            sizes = [self.store.db.path.stat().st_size, *(row['size'] for row in rows)]
            limit = self.store.settings.backup_max_bytes
            if len(rows) > 50000 or tar_bytes(sizes) > limit:
                raise ArchiveLimit('size')
            with self.archive_lock:
                self._verify_volume(volume)
                used = archive_bytes(self.archive_stats(volume))
            if shutil.disk_usage(volume).free < sum(sizes) * 3 + 16 * 1024**2:
                raise BackupFailure('disk_space')
            for directory in ('snapshot', 'snapshot/db', 'snapshot/private'):
                os.mkdir(directory, 0o700, dir_fd=workspace)
            # sqlite3.backup requires a pathname. Keep that short-lived file beside
            # the live private data; every write to removable media uses a pinned fd.
            with closing(sqlite3.connect(db)) as target:
                page_size = con.execute("PRAGMA page_size").fetchone()[0]
                con.backup(target, pages=256, progress=lambda status, remaining, pages: self.check_size(pages * page_size, limit))
            previous = None
            for row in rows:
                name = self.store._version_path(row['config_id'], row['version']).relative_to(self.store.root)
                if row['config_id'] != previous:
                    os.mkdir('snapshot/' + str(name.parent.parent), 0o700, dir_fd=workspace)
                    os.mkdir('snapshot/' + str(name.parent), 0o700, dir_fd=workspace)
                    previous = row['config_id']
                self._copy_version(workspace, name, row)
        return self.store.settings.backup_quota_bytes - used

    def _copy_version(self, workspace, name, row):
        with self.store._version_directory(row['config_id']) as directory, open_at(directory, name.name, 'rb') as src:
            info = os.fstat(src.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != row['size']:
                raise ValueError('version size')
            with open_at(workspace, 'snapshot/' + str(name), 'xb') as dest:
                tarfile.copyfileobj(src, dest, info.st_size, bufsize=CHUNK)

    def _pack_snapshot(self, workspace, files):
        manifest = json.dumps({'format': 1, 'created_at': now(), 'files': files}).encode()
        if len(manifest) > 16 * 1024**2:
            raise ArchiveLimit('manifest size')
        self.check_size(tar_bytes([len(manifest), *(meta['size'] for meta in files.values())]), self.store.settings.backup_max_bytes)
        with open_at(workspace, 'archive.tar.gz', 'xb') as output:
            compressed = HashingStream(output)
            with tarfile.open(name=output.name, fileobj=compressed, mode='w:gz', format=tarfile.USTAR_FORMAT) as tar:
                for name, meta in files.items():
                    with open_at(workspace, 'snapshot/' + name, 'rb') as src:
                        info = tar.gettarinfo(fileobj=src, arcname=name)
                        if not info.isreg() or info.size != meta['size']:
                            raise ValueError('snapshot size')
                        reader = HashingStream(src)
                        tar.addfile(info, reader)
                        if reader.sha256.hexdigest() != meta['sha256'] or src.read(1):
                            raise ValueError('snapshot digest')
                info = tarfile.TarInfo('manifest.json')
                info.size = len(manifest)
                info.mode = 0o600
                tar.addfile(info, io.BytesIO(manifest))
        return compressed.result()

    def _retry_failure(self, ident, code):
        # Retry only the terminal DB write, outside both storage locks.
        # If stopped, startup will mark the unfinished row as interrupted.
        delay = 0.5
        while not self.stopping.wait(delay):
            try:
                self.update(ident, 'failed', error_code=code)
                return
            except sqlite3.Error:
                delay = min(delay * 2, 30)

    @contextmanager
    def download(self, ident):
        with ExitStack() as stack:
            try:
                result = self._verified_download(ident, stack)
            except OSError:
                raise AppError(503, '备份暂时无法读取，请检查目录权限和磁盘后重试') from None
            yield result

    def _verified_download(self, ident, stack):
        name = ident + '.mcmbackup'
        with self.archive_lock:
            row = self.get(ident)
            with self._archive_directory() as directory:
                volume = os.dup(directory)
                stack.callback(os.close, volume)
                reverify = recoverable_archive(row)
                if row['status'] != 'ready' and not reverify:
                    raise AppError(409, '备份不可下载')
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    stack.callback(os.close, fd)
                except FileNotFoundError:
                    self._verify_volume(volume)
                    self.update(ident, 'failed', volume=volume, error_code='archive_missing')
                    self.archive_checks.pop(ident, None)
                    raise AppError(409, '备份归档缺失') from None
                except OSError as exc:
                    if exc.errno not in {errno.ELOOP, errno.ENXIO}:
                        raise
                    self._verify_volume(volume)
                    self.update(ident, 'failed', volume=volume, error_code='archive_corrupt')
                    raise AppError(409, '备份归档异常') from None
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != row['size']:
                self._finish_archive_check(volume, row, info, matches=False)
            archive = stack.enter_context(os.fdopen(fd, 'rb', closefd=False))
            check = self.archive_checks[ident]
        # Verify and serve the open inode. Lists and deletions can proceed during hashing.
        matches = check.matches(archive, row['sha256'])
        self._verify_volume(volume)
        if reverify or not matches:
            self._finish_archive_check(volume, row, info, matches)
        archive.seek(0)
        return archive, row

    def _finish_archive_check(self, volume, row, info, matches):
        ident = row['id']
        with self.archive_lock:
            latest = self.get(ident)
            self._verify_volume(volume)
            try:
                current = os.stat(ident + '.mcmbackup', dir_fd=volume, follow_symlinks=False)
            except FileNotFoundError:
                raise AppError(409, '备份归档已移除，请刷新列表') from None
            if (archive_identity(current) != archive_identity(info) or latest['size'] != row['size']
                    or latest['sha256'] != row['sha256']
                    or (latest['status'] != 'ready' and not recoverable_archive(latest))):
                raise AppError(409, '备份在校验期间发生变化，请刷新后重试')
            if not matches:
                self.update(ident, 'failed', volume=volume, error_code='archive_corrupt')
                raise AppError(409, '备份完整性校验失败')
            if latest['status'] != 'ready':
                self.update(ident, 'ready', volume=volume, error_code=None)
            row.update(status='ready', error_code=None)

    def delete(self, ident):
        with self.archive_lock, self.store.db.connect() as con, self._archive_directory() as directory:
            if ident.startswith('file-'):
                for name, info in self.archive_stats(directory).items():
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    path = self.root / name
                    if self.unregistered_id(path) == ident and not con.execute(
                        'SELECT 1 FROM backup_jobs WHERE id=?', (path.stem,)
                    ).fetchone():
                        os.unlink(name, dir_fd=directory)
                        os.fsync(directory)
                        return
                raise AppError(404, '未登记的备份不存在')
            row = self.get(ident)
            if row['status'] not in {'ready', 'failed'}:
                raise AppError(409, '任务进行中，不能删除')
            ident = str(uuid.UUID(ident))
            try:
                self._remove_work(directory, ident)
                with suppress(FileNotFoundError):
                    os.unlink(ident + '.mcmbackup', dir_fd=directory)
                os.fsync(directory)
            except OSError:
                raise AppError(503, '备份文件清理未完成，请检查目录权限和磁盘后重新删除') from None
            con.execute('DELETE FROM backup_jobs WHERE id=?', (ident,))
            self.archive_checks.pop(ident, None)
