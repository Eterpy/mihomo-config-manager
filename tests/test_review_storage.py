import sqlite3
import threading
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace

import pytest

from app.backups import Backups
from app.errors import AppError, MissingDatabase
from app.services import Store
from tests.test_backups import PASSWORD, finish


def ready_archive(client, backups):
    created = client.post('/api/backups', json={'password': PASSWORD})
    assert created.status_code == 202
    ident = created.json()['id']
    backups.pool.submit(lambda: None).result(timeout=5)
    row = backups.get(ident)
    assert row['status'] == 'ready'
    return row, backups.root / (ident + '.mcmbackup')


@pytest.mark.parametrize('fault', ['missing-root', 'stat-error',
    pytest.param('permissions', marks=pytest.mark.skipif(os.geteuid() == 0, reason='requires non-root'))])
def test_incomplete_scan_preserves_all_jobs(client, application, tmp_path, monkeypatch, fault):
    backups = application.state.backups
    first, first_path = ready_archive(client, backups)
    second, second_path = ready_archive(client, backups)
    if fault == 'permissions':
        backups.root.chmod(0)
    elif fault == 'missing-root':
        backups.root.rename(tmp_path / 'offline')
    else:
        # A real absence must not be recorded from a scan that fails later.
        first_path.rename(tmp_path / 'offline')
    try:
        with monkeypatch.context() as patch:
            if fault == 'stat-error':
                real_stat = os.stat
                def unavailable(path, *args, **kwargs):
                    if path == second_path.name and kwargs.get('dir_fd') is not None:
                        raise OSError('injected stat failure')
                    return real_stat(path, *args, **kwargs)
                patch.setattr(os, 'stat', unavailable)
            assert client.get('/api/backups').status_code == 503
            if fault == 'stat-error':
                job = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
                assert finish(client, job)['error_code'] == 'storage_error'
            else:
                assert client.head('/api/backups/' + first['id'] + '/download').status_code == 503
            assert backups.get(first['id']) == first and backups.get(second['id']) == second
    finally:
        if fault == 'permissions':
            backups.root.chmod(0o700)
        elif fault == 'missing-root':
            (tmp_path / 'offline').rename(backups.root)
        else:
            (tmp_path / 'offline').rename(first_path)
    assert client.get('/api/backups').status_code == 200
    for job, path in [(first, first_path), (second, second_path)]:
        assert client.get('/api/backups/' + job['id'] + '/download').content == path.read_bytes()


def test_offline_mount_at_restart_does_not_create_empty_archive_directory(client, application, tmp_path):
    backups = application.state.backups
    row, path = ready_archive(client, backups)
    offline = tmp_path / 'unmounted'
    backups.root.rename(offline)
    with closing(Backups(backups.store)) as reopened:
        with pytest.raises(AppError) as error:
            reopened.list()
        assert error.value.status == 503 and reopened.get(row['id']) == row
        assert not backups.root.exists()
        leftover = offline / ('.work-' + row['id'])
        leftover.mkdir()
        (leftover / 'snapshot').write_bytes(b'fixture')
        offline.rename(backups.root)
        job = reopened.create(PASSWORD)['id']
        reopened.pool.submit(lambda: None).result(timeout=5)
        assert not (backups.root / leftover.name).exists() and reopened.get(job)['status'] == 'ready'
        with reopened.download(row['id']) as (archive, restored):
            assert archive.read() == path.read_bytes() and restored == row


@pytest.mark.parametrize('request_kind', ['GET', 'HEAD', 'range', 'damaged', 'truncated', 'symlink', 'incomplete-metadata'])
def test_missing_archive_reverified_on_demand(client, application, tmp_path, monkeypatch, request_kind):
    backups = application.state.backups
    row, path = ready_archive(client, backups)
    ident = row['id']
    url = '/api/backups/' + ident + '/download'
    data = path.read_bytes()
    saved = tmp_path / 'saved'
    path.rename(saved)
    missing, = client.get('/api/backups').json()['items']
    assert missing['error_code'] == 'archive_missing' and not missing.get('can_reverify')
    assert client.get(url).status_code == 409
    if request_kind == 'symlink':
        path.symlink_to(saved)
    else:
        saved.rename(path)
    if request_kind == 'damaged':
        path.write_bytes(b'X' + data[1:])
    elif request_kind == 'truncated':
        path.write_bytes(data[:-1])
    elif request_kind == 'incomplete-metadata':
        backups.update(ident, 'failed', error_code='archive_missing', sha256=None)
    digest = hashlib.file_digest
    reads = []
    def counted(file, algorithm):
        reads.append(file.fileno())
        return digest(file, algorithm)
    monkeypatch.setattr(hashlib, 'file_digest', counted)
    item, = client.get('/api/backups').json()['items']
    assert not reads and item['status'] == 'failed'
    if request_kind in {'symlink', 'incomplete-metadata'}:
        assert not item.get('can_reverify') and client.get(url).status_code == 409
        return
    assert bool(item.get('can_reverify')) == (request_kind != 'truncated')
    if request_kind in {'damaged', 'truncated'}:
        assert client.get(url).status_code == 409 and backups.get(ident)['error_code'] == 'archive_corrupt'
        assert bool(client.get('/api/backups').json()['items'][0].get('can_reverify')) == (request_kind == 'damaged')
        path.write_bytes(data)
        assert client.get('/api/backups').json()['items'][0]['can_reverify']
        assert client.get(url).content == data and backups.get(ident) == row
        return
    if request_kind == 'range':
        response = client.get(url, headers={'Range': 'bytes=1-9'})
        assert response.status_code == 206 and response.content == data[1:10]
    elif request_kind == 'HEAD':
        response = client.head(url)
        assert response.status_code == 200 and response.content == b'' and int(response.headers['content-length']) == len(data)
    else:
        response = client.get(url)
        assert response.status_code == 200 and response.content == data
    assert response.headers['etag'] == '"' + row['sha256'] + '"'
    assert backups.get(ident) == row and len(reads) == 1
    assert client.get(url).content == data and len(reads) == 1


def test_partial_copy_completed_after_listing(client, application):
    jobs = application.state.backups
    row, path = ready_archive(client, jobs)
    original = path.read_bytes()
    path.write_bytes(original[:len(original)//2])
    partial, = client.get('/api/backups').json()['items']
    assert partial['error_code'] == 'archive_corrupt' and not partial.get('can_reverify')
    url = '/api/backups/' + row['id'] + '/download'
    assert client.head(url).status_code == 409
    with path.open('ab') as out:
        out.write(original[len(original)//2:])
    assert client.get('/api/backups').json()['items'][0]['can_reverify']
    result = client.get(url, headers={'Range': 'bytes=3-17'})
    assert result.status_code == 206 and result.content == original[3:18]
    assert jobs.get(row['id']) == row and client.get(url).content == original


@pytest.mark.parametrize('change', ['delete', 'replace', 'concurrent', 'read-error', 'remount'])
def test_reverify_rechecks_job_and_inode(client, application, tmp_path, monkeypatch, change):
    backups = application.state.backups
    row, path = ready_archive(client, backups)
    ident = row['id']
    reason = 'archive_corrupt' if change in {'replace', 'remount'} else 'archive_missing'
    backups.update(ident, 'failed', error_code=reason)
    url = '/api/backups/' + ident + '/download'
    entered, release = threading.Event(), threading.Event()
    digest = hashlib.file_digest
    reads = []
    def paused(file, algorithm):
        reads.append(file.fileno())
        entered.set()
        assert release.wait(5)
        if change == 'read-error':
            raise OSError('temporary read error')
        return digest(file, algorithm)
    with monkeypatch.context() as patch, ThreadPoolExecutor() as pool:
        patch.setattr(hashlib, 'file_digest', paused)
        pending = pool.submit(client.head, url)
        try:
            assert entered.wait(4)
            if change == 'delete':
                assert client.delete('/api/backups/' + ident).status_code == 204
            elif change == 'replace':
                other = tmp_path / 'different'
                other.write_bytes(path.read_bytes())
                other.replace(path)
            elif change == 'remount':
                backups.root.rename(tmp_path / 'original')
                backups.root.mkdir()
            elif change == 'concurrent':
                second = pool.submit(client.get, url)
        finally:
            release.set()
        response = pending.result(timeout=5)
        if change == 'concurrent':
            assert second.result(timeout=5).status_code == response.status_code == 200
            assert len(reads) == 1 and backups.get(ident) == row
        elif change == 'delete':
            assert response.status_code == 404 and client.get('/api/backups/' + ident).status_code == 404
        else:
            assert response.status_code == (503 if change in {'remount', 'read-error'} else 409)
            assert backups.get(ident)['error_code'] == reason
    if change == 'remount':
        backups.root.rmdir()
        (tmp_path / 'original').rename(backups.root)
    if change in {'replace', 'remount', 'read-error'}:
        assert client.get(url).status_code == 200 and backups.get(ident) == row


@pytest.mark.parametrize('empty_db', [False, True])
def test_missing_database_preserves_all_files(settings, tmp_path, empty_db):
    source = tmp_path / 'source.yml'
    source.write_bytes(b'x: 1')
    store = Store(settings)
    item = store.create(source, 'config.yml', 'config')
    published = next(store.published.iterdir())
    private = store.private / item['id'] / 'versions/1.yaml'
    backup = store.root / 'backups/archive.mcmbackup'
    backup.parent.mkdir()
    backup.write_bytes(b'archive')
    store.close()
    store.db.path.unlink()
    if empty_db:
        store.db.path.touch()
    with pytest.raises(MissingDatabase):
        Store(settings)
    assert private.read_bytes() == published.read_bytes() == source.read_bytes()
    assert backup.read_bytes() == b'archive'


@pytest.mark.parametrize('evidence', ['marker', 'private', 'published', 'backups'])
def test_each_guard_before_database_creation(settings, evidence):
    root = settings.data_dir
    path = root / {'marker': 'db/.initialized', 'private': 'private/orphan',
                   'published': 'published/orphan', 'backups': 'backups/orphan'}[evidence]
    path.parent.mkdir(parents=True)
    path.touch()
    with pytest.raises(MissingDatabase):
        Store(settings)
    assert path.exists() and not (root / 'db/manager.sqlite3').exists()


def test_upgrade_adds_marker_and_quarantines_uncommitted_create(settings, tmp_path, monkeypatch):
    store = Store(settings)
    marker = store.db.path.with_name('.initialized')
    marker.unlink()
    source = tmp_path / 'input.yaml'
    source.write_bytes(b'x: 1')
    connect = store.db.connect

    @contextmanager
    def fail_commit():
        with connect() as con:
            yield con
            raise sqlite3.OperationalError('injected commit failure')

    monkeypatch.setattr(store.db, 'connect', fail_commit)
    with pytest.raises(AppError):
        store.create(source, 'test.yaml', 'test')
    store.close()
    reopened = Store(settings)
    try:
        assert marker.stat().st_mode & 0o777 == 0o600
        assert reopened.list() == []
        isolated, = (reopened.root / 'quarantine').rglob('1.yaml')
        assert isolated.read_bytes() == source.read_bytes()
    finally:
        reopened.close()


def test_unregistered_archive_requires_explicit_deletion(client, application):
    backups = application.state.backups
    path = backups.root / 'saved-by-operator.mcmbackup'
    path.write_bytes(b'offline copy')
    restarted = Backups(application.state.store)
    restarted.close()
    result = client.get('/api/backups').json()
    item, = result['items']
    assert item['status'] == 'unregistered' and item['filename'] == path.name
    assert result['used_bytes'] == path.stat().st_size
    assert client.delete('/api/backups/' + item['id']).status_code == 204
    assert not path.exists()


@pytest.mark.parametrize('fault,code', [('missing', 'archive_missing'), ('truncate', 'archive_corrupt'), ('change', 'archive_corrupt')])
def test_backup_integrity(client, application, upload, fault, code):
    upload()
    backup = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, backup)['status'] == 'ready'
    path = application.state.backups.root / (backup + '.mcmbackup')
    if fault == 'missing':
        path.unlink()
        restarted = Backups(application.state.store)
        restarted.close()
    elif fault == 'truncate':
        path.write_bytes(b'x')
    else:
        with path.open('r+b') as stream:
            stream.write(b'X')
    api = '/api/backups/' + backup
    if fault != 'change':
        assert client.get('/api/backups').json()['items'][0]['error_code'] == code
    assert client.get(api + '/download').status_code == 409
    assert client.get(api).json()['error_code'] == code


def test_backup_quota_uses_actual_size_and_accounts_for_unregistered_files(client, application, upload):
    store = application.state.store
    limit = 1024**2
    store.settings = replace(store.settings, backup_max_bytes=limit, backup_quota_bytes=limit)
    upload()
    def create():
        return finish(client, client.post('/api/backups', json={'password': PASSWORD}).json()['id'])
    saved = create()
    assert saved['status'] == 'ready'
    list_result = client.get('/api/backups').json()
    assert list_result['quota_bytes'] == list_result['max_bytes'] == limit
    root = application.state.backups.root
    (root / 'keep.mcmbackup').write_bytes(b'0' * (limit - saved['size'] - 32))
    failed = create()
    assert failed['error_code'] == 'quota_exceeded'
    assert not (root / (failed['id'] + '.mcmbackup')).exists()
    store.settings = replace(store.settings, backup_max_bytes=1024)
    assert create()['error_code'] == 'too_large'


def test_verified_download_survives_delete(client, application, upload, monkeypatch):
    upload()
    task = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, task)['status'] == 'ready'
    backups = application.state.backups
    digest = hashlib.file_digest
    hashing, resume = threading.Event(), threading.Event()

    def paused_digest(file, algorithm):
        hashing.set()
        assert resume.wait(5)
        return digest(file, algorithm)

    def download_header():
        with backups.download(task) as (archive, _):
            return archive.read(8)

    monkeypatch.setattr(hashlib, 'file_digest', paused_digest)
    with ThreadPoolExecutor() as pool:
        download = pool.submit(download_header)
        try:
            assert hashing.wait(2)
            assert pool.submit(backups.list).result(timeout=2)['items'][0]['status'] == 'ready'
            pool.submit(backups.delete, task).result(timeout=2)
        finally:
            resume.set()
        assert download.result(timeout=2) == b'MCMBAK01'
    assert client.get(f'/api/backups/{task}/download').status_code == 404


def test_verified_backup_get_head_and_ranges(client, application, upload):
    upload()
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    job = finish(client, ident)
    assert job['status'] == 'ready'
    archive = (application.state.backups.root / (ident + '.mcmbackup')).read_bytes()
    size = len(archive)
    url = f'/api/backups/{ident}/download'
    etag = '"' + job['sha256'] + '"'
    for spec, start, end in [('0-99', 0, 99), ('100-', 100, size-1), ('-10', size-10, size-1),
                             (f'10-{size+20}', 10, size-1)]:
        part = client.get(url, headers={'Range': 'bytes=' + spec, 'If-Range': etag})
        assert part.status_code == 206 and part.content == archive[start:end+1]
        assert part.headers['content-range'] == f'bytes {start}-{end}/{size}'
        assert int(part.headers['content-length']) == end-start+1
        assert part.headers['etag'] == etag and part.headers['accept-ranges'] == 'bytes'
    for headers in [{'Range': 'bytes=1-2', 'If-Range': '"other"'}, {'Range': 'bytes=0-2,6-10'}]:
        full = client.get(url, headers=headers)
        assert full.status_code == 200 and full.content == archive
    for spec in [f'{size}-', '3-2', '-0']:
        invalid = client.get(url, headers={'Range': 'bytes=' + spec})
        assert invalid.status_code == 416 and invalid.headers['content-range'] == f'bytes */{size}'
    head = client.head(url)
    assert head.status_code == 200 and not head.content and int(head.headers['content-length']) == size
    assert head.headers['etag'] == etag
    part_head = client.head(url, headers={'Range': 'bytes=-10'})
    assert part_head.status_code == 206 and part_head.headers['content-length'] == '10' and not part_head.content


def test_concurrent_ranges_share_digest_and_recheck_modified_archive(client, application, upload, monkeypatch, tmp_path):
    upload()
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, ident)['status'] == 'ready'
    path = application.state.backups.root / (ident + '.mcmbackup')
    url = f'/api/backups/{ident}/download'
    digest = hashlib.file_digest
    calls = []
    def count_digest(file, algorithm):
        calls.append(os.fstat(file.fileno()).st_ino)
        return digest(file, algorithm)
    monkeypatch.setattr(hashlib, 'file_digest', count_digest)
    start = threading.Barrier(9)
    def request(index):
        start.wait(timeout=5)
        if index == 8:
            return client.head(url).status_code
        return client.get(url, headers={'Range': f'bytes={index}-{index}'}).status_code
    with ThreadPoolExecutor(max_workers=9) as pool:
        assert list(pool.map(request, range(9))) == [206] * 8 + [200]
    assert len(calls) == 1

    before = path.stat()
    replacement = tmp_path / 'replacement.mcmbackup'
    replacement.write_bytes(path.read_bytes())
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(path)
    assert client.head(url).status_code == 200 and len(calls) == 2
    with path.open('r+b') as stream:
        stream.write(b'X')
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert client.get(url, headers={'Range': 'bytes=1-10'}).status_code == 409
    assert len(calls) == 3
    assert client.get(f'/api/backups/{ident}').json()['error_code'] == 'archive_corrupt'


@pytest.mark.parametrize('level', ['config', 'versions'])
def test_version_write_requires_real_directories(client, application, upload, tmp_path, level):
    item = upload().json()
    store = application.state.store
    directory = store.private / item['id']
    if level == 'versions':
        directory /= 'versions'
    directory.rename(tmp_path / 'saved')
    outside = tmp_path / 'outside'
    outside.mkdir()
    directory.symlink_to(outside, target_is_directory=True)
    base = '/api/configs/' + item['id']
    for content in [b'x: 2', b'proxies: []\n']:
        response = client.put(base + '/content', params={'expected_current_version': 1},
                              files={'file': ('new.yaml', content)})
        assert response.status_code == 503 and '检查挂载和目录权限' in response.json()['detail']
        assert list(outside.iterdir()) == []
        assert client.get(base).json() == item
        assert len(client.get(base + '/versions').json()) == 1
        assert client.get('/api/status').json()['ready']


@pytest.mark.parametrize('level', ['config', 'versions'])
def test_disable_keeps_pending_intent_if_pruning_directory_is_invalid(client, application, upload, tmp_path, level):
    store = application.state.store
    item = upload().json()
    ident = item['id']
    base = '/api/configs/' + ident
    directory = store.private / ident
    if level == 'versions':
        directory /= 'versions'
    original = tmp_path / 'saved'
    directory.rename(original)
    outside = tmp_path / 'outside'
    target = outside if level == 'versions' else outside / 'versions'
    target.mkdir(parents=True)
    marker = target / 'keep.txt'
    marker.write_bytes(b'preserve')
    directory.symlink_to(outside)
    response = client.post(base + '/disable', params={'expected_updated_at': item['updated_at']})
    assert response.status_code == 503
    assert marker.read_bytes() == b'preserve'
    assert not client.get('/api/status').json()['ready']
    assert client.get(base).json()['status'] == 'pending'
    directory.unlink()
    original.rename(directory)
    store.recover()
    row = client.get(base).json()
    assert row['status'] == 'ready' and not row['enabled']
    assert (store.private / ident / 'versions/1.yaml').is_file()


def test_create_checks_private_directory_before_writing(client, application, upload, tmp_path, monkeypatch):
    from uuid import uuid4
    ident = uuid4()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (application.state.store.private / str(ident)).symlink_to(outside)
    monkeypatch.setattr('app.services.uuid.uuid4', lambda: ident)
    assert upload().status_code == 503
    assert list(outside.iterdir()) == []
    assert client.get('/api/configs').json() == []
    assert client.get('/api/status').json()['ready']


def test_backup_list_skips_disappeared_file(client, application, monkeypatch):
    backups = application.state.backups
    missing = backups.root / 'missing.mcmbackup'
    present = backups.root / 'present.mcmbackup'
    present.write_bytes(b'keep')
    listdir = os.listdir
    def include_removed(directory):
        names = listdir(directory)
        return names + [missing.name] if present.name in names else names
    monkeypatch.setattr(os, 'listdir', include_removed)
    response = client.get('/api/backups')
    assert response.status_code == 200
    assert response.json()['used_bytes'] == 4
    assert [item['filename'] for item in response.json()['items']] == [present.name]


def test_list_during_backup_publication_failure(client, application, monkeypatch):
    backups = application.state.backups
    update, unlink = backups.update, os.unlink
    cleaning, resume = threading.Event(), threading.Event()

    def fail_ready(ident, state, **values):
        if state == 'ready':
            assert (backups.root / (ident + '.mcmbackup')).is_file()
            raise sqlite3.OperationalError('injected')
        update(ident, state, **values)

    def pause_cleanup(path, *args, **kwargs):
        if str(path).endswith('.mcmbackup') and kwargs.get('dir_fd') is not None:
            cleaning.set()
            assert resume.wait(5)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(backups, 'update', fail_ready)
    monkeypatch.setattr(os, 'unlink', pause_cleanup)
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    with ThreadPoolExecutor() as pool:
        try:
            assert cleaning.wait(5)
            listing = pool.submit(client.get, '/api/backups')
            acquired = backups.archive_lock.acquire(blocking=False)
            if acquired:
                backups.archive_lock.release()
            assert not acquired
        finally:
            resume.set()
        result = listing.result(timeout=5)
    assert result.status_code == 200
    assert result.json()['used_bytes'] == 0
    item, = result.json()['items']
    assert (item['id'], item['status'], item['error_code']) == (ident, 'failed', 'storage_error')


@pytest.mark.parametrize('fault', ['missing', 'symlink', 'file',
    pytest.param('unsearchable', marks=pytest.mark.skipif(os.geteuid() == 0, reason='directory permissions require non-root'))])
def test_directory_damage_reported_before_publication(client, upload, application, tmp_path, fault):
    store = application.state.store
    item = upload().json()
    base = '/api/configs/' + item['id']
    revision = {'expected_updated_at': item['updated_at']}
    directory = store.private / item['id'] / 'versions'
    directory.rename(tmp_path / 'saved')
    if fault == 'symlink':
        directory.symlink_to(tmp_path / 'saved')
    elif fault == 'file':
        directory.touch()
    elif fault == 'unsearchable':
        directory.mkdir(mode=0o400)
    link = store.subscription_url(item['id'])
    for action in ['enable', 'rotate-token']:
        response = client.post(base + '/' + action, params=revision)
        assert response.status_code == 503 and '离线恢复' in response.json()['detail']
    updated = client.put(base + '/content?expected_current_version=1', files={'file': ('x.yaml', b'v: 2')})
    assert updated.status_code == 503 and '离线恢复' in updated.json()['detail']
    assert client.get(base).json() == item and store.subscription_url(item['id']) == link
    with store.db.connect() as con:
        assert not con.execute('SELECT 1 FROM operations').fetchone()
    assert client.get('/api/status').json()['ready']


@pytest.mark.parametrize('change,status', [('replace', 200), ('delete', 404), ('damage', 503)])
def test_current_preview_racing_with_change(client, upload, application, monkeypatch, change, status):
    store = application.state.store
    store.settings = replace(store.settings, history_versions=0)
    item = upload().json()
    base = '/api/configs/' + item['id']
    selected, resume = threading.Event(), threading.Event()
    read = store._read_version
    reads = []
    def paused_read(ident, row):
        reads.append(row['version'])
        selected.set()
        assert resume.wait(5)
        return read(ident, row)
    monkeypatch.setattr(store, '_read_version', paused_read)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(client.get, base + '/preview')
        try:
            assert selected.wait(5)
            if change == 'replace':
                update = client.put(base + '/content?expected_current_version=1', files={'file': ('x.yaml', b'v: 2')})
                assert update.status_code == 200
            elif change == 'delete':
                assert client.delete(base, params={'expected_updated_at': item['updated_at']}).status_code == 204
            else:
                (store.private / item['id'] / 'versions/1.yaml').unlink()
        finally:
            resume.set()
        response = pending.result(timeout=5)
    assert response.status_code == status
    if change == 'replace':
        assert reads == [1, 2] and response.content == b'v: 2'
    else:
        assert reads == [1]
