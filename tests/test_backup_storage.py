"""Binding, remounts and crash boundaries use disposable backup directories."""
from contextlib import closing
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

import app.backups as archives
import app.backup_storage as binding
from app.backups import Backups
from app.errors import AppError
from app.services import Store, open_directory
from tests.test_backups import PASSWORD


def assert_offline(call, *args):
    with pytest.raises(AppError) as exc:
        call(*args)
    assert exc.value.status == 503


def make_backup(jobs):
    ident = jobs.create(PASSWORD)['id']
    jobs.pool.submit(lambda: None).result(timeout=10)
    assert jobs.get(ident)['status'] == 'ready'
    return ident


def test_first_backup_preserves_lost_found(settings):
    reserved = settings.data_dir / 'backups/lost+found'
    reserved.mkdir(parents=True, mode=0o700)
    evidence = reserved / 'recovered'
    evidence.write_bytes(b'filesystem recovery')
    def metadata():
        return [(s.st_uid, s.st_gid, s.st_mode) for s in (reserved.stat(), evidence.stat())]
    before = metadata()
    with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
        make_backup(jobs)
    assert metadata() == before and evidence.read_bytes() == b'filesystem recovery'


@pytest.mark.parametrize('entry', ['file', 'link', 'archive.mcmbackup', '.backup-storage-id', 'other'])
def test_first_backup_disk_evidence_blocks_new_database(settings, tmp_path, entry):
    from app.errors import MissingDatabase
    disk = settings.data_dir / 'backups'
    disk.mkdir(parents=True)
    if entry == 'link':
        (disk / 'lost+found').symlink_to(tmp_path, target_is_directory=True)
    else:
        (disk / ('lost+found' if entry == 'file' else entry)).touch()
    with pytest.raises(MissingDatabase):
        Store(settings)
    assert not (settings.data_dir / 'db/manager.sqlite3').exists()


def test_first_failed_job_offline_restart_delete(settings, tmp_path, monkeypatch):
    disk = tmp_path / 'detached'
    source = tmp_path / 'fixture.yaml'
    source.write_bytes(b'sample: true\n')
    with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
        config = store.create(source, source.name, 'sample')
        encrypt = archives.encrypt
        def detach(*args):
            jobs.root.rename(disk)
            return encrypt(*args)
        with monkeypatch.context() as patch:
            patch.setattr(archives, 'encrypt', detach)
            job = jobs.create(PASSWORD)['id']
            jobs.pool.submit(lambda: None).result(timeout=10)
        row = jobs.get(job)
        assert row['status'] == 'failed' and row['size'] == 0 and row['sha256'] is None
        evidence = disk / ('.work-' + job) / 'snapshot/private' / config['id'] / 'versions/1.yaml'
        assert evidence.read_bytes() == source.read_bytes()
    with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
        assert store.preview(config['id']) == source.read_bytes()
        assert not jobs.root.exists()
        assert_offline(jobs.list)
        assert_offline(jobs.delete, job)
        assert jobs.get(job) == row and evidence.exists()
        disk.rename(jobs.root)
        assert jobs.list()['items'] == [row]
        assert not (jobs.root / ('.work-' + job)).exists()
        jobs.delete(job)
        assert jobs.list()['items'] == []
        assert (jobs.root / binding.MARKER).is_file()


@pytest.mark.parametrize('foreign', [False, True])
def test_substitute_after_all_jobs_deleted(settings, tmp_path, foreign):
    with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
        job = make_backup(jobs)
        jobs.delete(job)
        original = tmp_path / 'original'
        jobs.root.rename(original)
        jobs.root.mkdir()
        if foreign:
            (jobs.root / binding.MARKER).write_text(str(uuid.uuid4()) + '\n')
        other = jobs.root / 'operator.mcmbackup'
        other.write_bytes(b'keep')
        jobs.root.chmod(0o750)
    with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
        before = {p.name: p.read_bytes() for p in jobs.root.iterdir()}
        assert_offline(jobs.create, PASSWORD)
        assert_offline(jobs.list)
        assert_offline(jobs.delete, jobs.unregistered_id(other))
        assert jobs.root.stat().st_mode & 0o777 == 0o750
        assert {p.name: p.read_bytes() for p in jobs.root.iterdir()} == before
        with store.db.connect() as con:
            assert not con.execute('SELECT 1 FROM backup_jobs').fetchone()
        jobs.root.rename(tmp_path / 'substitute')
        original.rename(jobs.root)
        assert jobs.list()['items'] == []
        assert jobs.get(make_backup(jobs))['status'] == 'ready'


def test_swap_during_delete_rolls_back_record(settings, tmp_path, monkeypatch):
    with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
        job = make_backup(jobs)
        row = jobs.get(job)
        name = job + '.mcmbackup'
        remove = jobs._remove_work
        entered, proceed = threading.Event(), threading.Event()
        def hold(directory, ident):
            remove(directory, ident)
            entered.set()
            assert proceed.wait(5)
        monkeypatch.setattr(jobs, '_remove_work', hold)
        with ThreadPoolExecutor() as pool:
            deleting = pool.submit(jobs.delete, job)
            try:
                assert entered.wait(5)
                jobs.root.rename(tmp_path / 'original')
                jobs.root.mkdir()
                (jobs.root / name).write_bytes(b'unrelated')
            finally:
                proceed.set()
            assert_offline(deleting.result, 5)
        assert (jobs.root / name).read_bytes() == b'unrelated'
        assert jobs.get(job) == row
        jobs.root.rename(tmp_path / 'other')
        (tmp_path / 'original').rename(jobs.root)
        jobs.delete(job)
        assert jobs.list()['items'] == []


def test_api_rejects_all_archive_operations_on_readable_substitute(client, application, tmp_path):
    jobs = application.state.backups
    job = make_backup(jobs)
    base = '/api/backups/' + job
    before = jobs.get(job)
    original = tmp_path / 'original'
    jobs.root.rename(original)
    jobs.root.mkdir(mode=0o750)
    sentinel = jobs.root / (job + '.mcmbackup')
    sentinel.write_bytes(b'belongs to substitute')
    unknown = jobs.root / 'foreign.mcmbackup'
    unknown.write_bytes(b'keep')
    mode = jobs.root.stat().st_mode
    for response in (client.get('/api/backups'), client.post('/api/backups', json={'password': PASSWORD}),
                     client.get(base + '/download'), client.head(base + '/download'), client.delete(base),
                     client.delete('/api/backups/' + jobs.unregistered_id(unknown))):
        assert response.status_code == 503
    assert jobs.get(job) == before and jobs.root.stat().st_mode == mode
    assert sentinel.read_bytes() == b'belongs to substitute' and unknown.read_bytes() == b'keep'
    assert set(jobs.root.iterdir()) == {unknown, sentinel}
    assert client.get('/api/configs').status_code == client.get('/api/status').status_code == 200
    jobs.root.rename(tmp_path / 'underlying')
    original.rename(jobs.root)
    assert client.get(base + '/download').status_code == 200
    assert client.delete(base).status_code == 204


def test_swap_during_snapshot_writes_only_to_original(settings, tmp_path, monkeypatch):
    with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
        src = tmp_path / 'fixture.yaml'
        src.write_bytes(b'value: fixture\n')
        config = store.create(src, src.name, 'fixture')
        entered, proceed = threading.Event(), threading.Event()
        copy = jobs._copy_version
        def hold(*args):
            entered.set()
            assert proceed.wait(5)
            copy(*args)
        monkeypatch.setattr(jobs, '_copy_version', hold)
        job = jobs.create(PASSWORD)['id']
        work = '.work-' + job
        name = job + '.mcmbackup'
        try:
            assert entered.wait(5)
            jobs.root.rename(tmp_path / 'original')
            jobs.root.mkdir()
            (jobs.root / work).mkdir()
            marker = jobs.root / work / 'encrypted'
            marker.write_bytes(b'keep')
            (jobs.root / name).write_bytes(b'keep')
        finally:
            proceed.set()
        jobs.pool.submit(lambda: None).result(timeout=10)
        assert jobs.get(job)['status'] == 'failed'
        assert (jobs.root / name).read_bytes() == marker.read_bytes() == b'keep'
        assert list(marker.parent.iterdir()) == [marker]
        assert store.preview(config['id']) == src.read_bytes()
        jobs.root.rename(tmp_path / 'foreign')
        (tmp_path / 'original').rename(jobs.root)
        jobs.list()
        assert not (jobs.root / work).exists() and not (jobs.root / name).exists()


def test_legacy_archive_requires_matching_digest(settings, tmp_path):
    with closing(Store(settings)) as store:
        with closing(Backups(store)) as jobs:
            job = make_backup(jobs)
            path = jobs.root / (job + '.mcmbackup')
            original = path.read_bytes()
            (jobs.root / binding.MARKER).unlink()
            (jobs.storage.db_dir / binding.MARKER).unlink()
        path.write_bytes(b'X' + original[1:])
        with closing(Backups(store)) as migrated:
            assert_offline(migrated.list)
            assert not (migrated.root / binding.MARKER).exists()
            assert migrated.get(job)['status'] == 'ready'
            path.write_bytes(original)
            assert migrated.list()['items'][0]['status'] == 'ready'
            label = (migrated.root / binding.MARKER).read_bytes()
            assert label == (migrated.storage.db_dir / binding.MARKER).read_bytes()
            for marker in [migrated.root / binding.MARKER, migrated.storage.db_dir / binding.MARKER]:
                assert marker.stat().st_mode & 0o777 == 0o600


def test_interrupted_binding_requires_confirmation(settings, monkeypatch):
    with closing(Store(settings)) as store:
        write = binding.write_id
        def interrupt(directory, ident):
            if os.path.samestat(os.fstat(directory), store.db.path.parent.stat()):
                raise OSError('injected')
            write(directory, ident)
        with monkeypatch.context() as patch:
            patch.setattr(binding, 'write_id', interrupt)
            with closing(Backups(store)) as jobs:
                assert_offline(jobs.create, PASSWORD)
                label = (jobs.root / binding.MARKER).read_bytes()
                assert not (jobs.storage.db_dir / binding.MARKER).exists()
        with closing(Backups(store)) as jobs:
            assert_offline(jobs.list)
            with store.db.connect() as con, open_directory(jobs.root) as directory:
                jobs.storage.bind(con, confirmed_directory=directory)
            assert jobs.list()['items'] == []
            assert (jobs.storage.db_dir / binding.MARKER).read_bytes() == label
            (jobs.root / binding.MARKER).write_text(str(uuid.uuid4()) + '\n')
            with store.db.connect() as con, open_directory(jobs.root) as directory:
                with pytest.raises(AppError, match='冲突'):
                    jobs.storage.bind(con, confirmed_directory=directory)
            assert (jobs.storage.db_dir / binding.MARKER).read_bytes() == label


def test_offline_cli_requires_original_directory_lock_and_confirmation(settings, monkeypatch, tmp_path):
    from app.settings import Settings
    monkeypatch.setattr(Settings, 'from_env', lambda: settings)
    monkeypatch.setattr(binding.sys.stdin, 'isatty', lambda: True)
    with closing(Store(settings)) as store:
        root = store.root / 'backups'
        root.mkdir()
        ident = str(uuid.uuid4())
        with store.db.connect() as con:
            con.execute("INSERT INTO backup_jobs(id,status,created_at) VALUES (?,'queued','fixture')", (ident,))
        with closing(Backups(store)) as jobs:
            assert_offline(jobs.create, PASSWORD)
            assert jobs.get(ident)['status'] == 'queued'
            with pytest.raises(SystemExit, match='维护锁'):
                binding.main()
    expected = settings.data_dir / 'db' / binding.MARKER
    monkeypatch.setattr('builtins.input', lambda: 'NO')
    with pytest.raises(SystemExit, match='取消'):
        binding.main()
    assert not expected.exists() and list(root.iterdir()) == []
    def switch_disk():
        root.rename(tmp_path / 'original')
        root.mkdir()
        return 'BIND'
    monkeypatch.setattr('builtins.input', switch_disk)
    with pytest.raises(SystemExit, match='确认期间'):
        binding.main()
    assert not expected.exists() and list(root.iterdir()) == []
    root.rmdir()
    (tmp_path / 'original').rename(root)
    monkeypatch.setattr('builtins.input', lambda: 'BIND')
    binding.main()
    assert expected.read_bytes() == (root / binding.MARKER).read_bytes()
    with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
        assert jobs.get(ident)['error_code'] == 'interrupted'
        jobs.delete(ident)
        assert jobs.list()['items'] == []
