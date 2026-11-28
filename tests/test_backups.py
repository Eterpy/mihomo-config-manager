from tests.helpers import link, revision
import json
import sqlite3
import time
from pathlib import Path

import pytest
from app.backups import unpack_verified, encrypt
from app.backup_cli import prepare
from app.services import Store
from dataclasses import replace

PASSWORD = 'test-passphrase-long-enough'


def finish(client, ident):
    for _ in range(200):
        row = client.get('/api/backups/' + ident).json()
        if row['status'] in {'ready', 'failed'}:
            return row
        time.sleep(.025)
    pytest.fail('backup timeout')


def test_history_rollback(upload, client):
    raw = b'\xef\xbb\xbfproxies: []\r\n'
    item = upload(raw).json()
    base = '/api/configs/' + item['id']
    old_link = link(client, item)
    client.put(base + '/content', params={'expected_current_version': 1}, files={'file': ('new.yaml', b'value: 2\n')})
    client.post(base + '/disable', params=revision(client, base))
    response = client.post(base + '/versions/1/rollback', json={'expected_current_version': 2})
    assert response.status_code == 200
    assert link(client, response.json()) == old_link
    assert response.json()['version'] == 3 and not response.json()['enabled']
    assert client.get(base + '/preview').content == raw
    assert client.get(base + '/versions').json()[0]['source_version'] == 1
    assert client.post(base + '/versions/1/rollback', json={'expected_current_version': 2}).status_code == 409
    assert client.get(base + '/versions/999/preview').status_code == 404


def test_backup_restore(upload, client, application, settings, tmp_path):
    item = upload().json()
    response = client.post('/api/backups', json={'password': PASSWORD})
    assert response.status_code == 202
    ident = response.json()['id']
    row = finish(client, ident)
    assert row['status'] == 'ready', row
    path = (application.state.backups.root / (ident + '.mcmbackup'))
    download = client.get(f'/api/backups/{ident}/download')
    assert download.content == path.read_bytes()
    assert 'no-store' in download.headers['cache-control']
    assert b'proxies' not in download.content and PASSWORD.encode() not in download.content
    info = prepare(path, tmp_path / 'new-host/data', PASSWORD, 1024**3)
    assert info['configs'] == 1
    restored = Store(replace(settings, data_dir=tmp_path / 'new-host/data', published_dir=None, state_dir=None))
    try:
        new = restored.list()[0]
        assert restored.subscription_url(new['id']) != link(client, item)
        assert restored.preview(new['id']) == b'proxies: []\n'
        assert len(list(restored.published.iterdir())) == 1
    finally:
        restored.close()
    with pytest.raises(Exception):
        unpack_verified(path, 'wrong-password-is-long-enough', tmp_path / 'bad')
    tampered = tmp_path / 'tampered'
    data = bytearray(path.read_bytes()); data[-20] ^= 1; tampered.write_bytes(data)
    with pytest.raises(Exception):
        unpack_verified(tampered, PASSWORD, tmp_path / 'tampered-output')
    assert not (tmp_path / 'tampered-output' / 'db').exists()
    assert client.delete(f'/api/backups/{ident}').status_code == 204
    assert not path.exists()


def test_restore_republishes_enabled_bytes_after_unpacking(upload, client, application, settings, tmp_path):
    content = b'payload: ' + b'a' * (256 * 1024) + b'\n'
    enabled = upload(content).json()
    disabled = upload(content, filename='disabled.yml').json()
    base = '/api/configs/' + disabled['id']
    assert client.post(base + '/disable', params=revision(client, base)).status_code == 200
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    archive_size = finish(client, ident)['size']
    destination = tmp_path / 'restored'
    prepare(application.state.backups.root / (ident + '.mcmbackup'), destination, PASSWORD, 1024**3)
    assert not (destination / 'published').exists()
    store = Store(replace(settings, data_dir=destination, published_dir=tmp_path / 'restored-public', state_dir=tmp_path / 'restored-state'))
    try:
        published, = store.published.iterdir()
        assert published.stat().st_size == enabled['size'] > 2 * archive_size
    finally:
        store.close()


def test_backup_auth_and_password(client):
    assert client.post('/api/backups', json={'password': 'short'}).status_code == 422
    assert client.post('/api/backups', json={'password': PASSWORD}, headers={'Origin': 'https://evil.test'}).status_code == 403
    assert client.get('/api/backups', headers={'Cf-Access-Jwt-Assertion': 'bad'}).status_code == 401


@pytest.mark.parametrize('separator', ['\n', '\r', '\r\n'])
def test_multiline_password_rejected_before_creating_job(client, separator):
    password = PASSWORD + separator + 'second line'
    response = client.post('/api/backups', json={'password': password})
    assert response.status_code == 422
    assert PASSWORD not in response.text
    assert client.get('/api/backups').json()['items'] == []


def test_status_responds_while_backup_insert_waits_for_sqlite(client, application, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    import threading

    db = application.state.store.db
    connect = db.connect
    inserting = threading.Event()

    @contextmanager
    def traced_connect():
        with connect() as con:
            con.set_trace_callback(lambda sql: inserting.set() if sql.startswith('INSERT INTO backup_jobs') else None)
            yield con

    monkeypatch.setattr(db, 'connect', traced_connect)
    with connect() as blocker, ThreadPoolExecutor() as requests:
        blocker.execute('BEGIN IMMEDIATE')
        create = requests.submit(client.post, '/api/backups', json={'password': PASSWORD})
        try:
            assert inserting.wait(3)
            status = requests.submit(client.get, '/api/status')
            assert status.result(timeout=2).json()['ready']
            assert not create.done()
        finally:
            blocker.rollback()
        assert create.result(timeout=3).status_code == 202


def test_postcommit_exclusive_lock_does_not_strand_backup(client, application, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    import threading

    db = application.state.store.db
    connect = db.connect
    inserted, locked = threading.Event(), threading.Event()
    with connect() as con:
        # Use SQLite's rollback journal so BEGIN EXCLUSIVE also blocks readers.
        assert con.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete'

    @contextmanager
    def pause_after_insert():
        statements = []
        with connect() as con:
            con.set_trace_callback(statements.append)
            yield con
        if any(sql.startswith('INSERT INTO backup_jobs') for sql in statements):
            inserted.set()
            assert locked.wait(3)

    monkeypatch.setattr(db, 'connect', pause_after_insert)
    with ThreadPoolExecutor() as requests, connect() as blocker:
        creation = requests.submit(client.post, '/api/backups', json={'password': PASSWORD})
        try:
            assert inserted.wait(3)
            blocker.execute('BEGIN EXCLUSIVE')
            locked.set()
            response = creation.result(timeout=2)
            assert response.status_code == 202
            job = response.json()
            assert job['status'] == 'queued' and job['size'] == 0 and job['sha256'] is None
        finally:
            locked.set()
            blocker.rollback()
    assert finish(client, job['id'])['status'] == 'ready'
    assert [r['status'] for r in client.get('/api/backups').json()['items']] == ['ready']


@pytest.mark.parametrize('failure', ['submit', 'commit'])
def test_rejected_backup_has_no_queued_record_or_worker(client, application, monkeypatch, failure):
    from contextlib import contextmanager
    from unittest.mock import Mock

    backups = application.state.backups
    db = backups.store.db
    connect = db.connect
    submit = backups.pool.submit
    futures = []

    def submit_job(*args):
        if failure == 'submit':
            raise RuntimeError('executor unavailable')
        future = submit(*args)
        futures.append(future)
        return future

    @contextmanager
    def fail_commit():
        with connect() as con:
            yield con
            raise sqlite3.OperationalError('commit failed')

    with monkeypatch.context() as patch:
        run = Mock()
        patch.setattr(backups.pool, 'submit', submit_job)
        patch.setattr(backups, 'run', run)
        if failure == 'commit':
            patch.setattr(db, 'connect', fail_commit)
        assert client.post('/api/backups', json={'password': PASSWORD}).status_code == 503
        for future in futures:
            future.result(timeout=2)
        run.assert_not_called()

    assert client.get('/api/backups').json()['items'] == []
    retry = client.post('/api/backups', json={'password': PASSWORD})
    assert retry.status_code == 202 and finish(client, retry.json()['id'])['status'] == 'ready'


def test_accepted_backup_records_failure_after_two_wal_write_timeouts(client, application, monkeypatch):
    import threading

    backups = application.state.backups
    update = backups.update
    before_snapshot = threading.Event()
    locked = threading.Event()
    retrying = threading.Event()
    timed_out = []

    def observed_update(ident, state, **values):
        if state == 'snapshotting':
            before_snapshot.set()
            assert locked.wait(3)
        if state == 'failed' and timed_out == ['snapshotting', 'failed']:
            retrying.set()
        try:
            update(ident, state, **values)
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            timed_out.append(state)
            raise

    monkeypatch.setattr(backups, 'update', observed_update)
    created = client.post('/api/backups', json={'password': PASSWORD})
    assert created.status_code == 202
    ident = created.json()['id']
    with backups.store.db.connect() as blocker:
        assert blocker.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert before_snapshot.wait(3)
        blocker.execute('BEGIN IMMEDIATE')
        locked.set()
        try:
            # Use the production 5-second busy timeout for both writes.
            assert retrying.wait(15)
            assert timed_out == ['snapshotting', 'failed']
            assert not list(backups.root.glob('.work-*'))
            assert client.get('/api/backups').json()['items'][0]['status'] == 'queued'
            assert client.post('/api/backups', json={'password': PASSWORD}).status_code == 429
        finally:
            blocker.rollback()

    # No request or restart is needed to repair the row.
    backups.pool.submit(lambda: None).result(timeout=4)
    failed = client.get('/api/backups/' + ident).json()
    assert (failed['status'], failed['error_code']) == ('failed', 'storage_error')
    assert client.delete('/api/backups/' + ident).status_code == 204
    another = client.post('/api/backups', json={'password': PASSWORD})
    assert another.status_code == 202 and finish(client, another.json()['id'])['status'] == 'ready'


@pytest.mark.parametrize('shutdown', [False, True])
def test_failure_record_retries_preserve_reason_and_stop_on_shutdown(client, application, monkeypatch, shutdown):
    import threading
    from app.backups import Backups, BackupFailure

    backups = application.state.backups
    update = backups.update
    retrying = threading.Event()
    attempts = []

    def unavailable(ident, state, **values):
        if state == 'snapshotting':
            raise BackupFailure('quota_exceeded')
        if state == 'failed':
            attempts.append(values['error_code'])
            if len(attempts) >= 2:
                retrying.set()
            if shutdown or len(attempts) <= 2:
                raise sqlite3.OperationalError('injected write failure')
        update(ident, state, **values)

    monkeypatch.setattr(backups, 'update', unavailable)
    response = client.post('/api/backups', json={'password': PASSWORD})
    assert response.status_code == 202 and retrying.wait(4)
    ident = response.json()['id']
    if shutdown:
        backups.close()
        restarted = Backups(backups.store)
        try:
            assert restarted.get(ident)['error_code'] == 'interrupted'
        finally:
            restarted.close()
    else:
        failed = finish(client, ident)
        assert (failed['status'], failed['error_code']) == ('failed', 'quota_exceeded')
        assert attempts == ['quota_exceeded'] * 3


def test_accepted_archive_delete_during_quota_accounting(client, application, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    backups = application.state.backups
    old = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, old)['status'] == 'ready'
    delete, archives = backups.delete, backups.archives
    accepted, enumerated = threading.Event(), threading.Event()
    deleting, resume = threading.Event(), threading.Event()

    def admitted_delete(ident):
        accepted.set()
        assert enumerated.wait(4)
        deleting.set()
        return delete(ident)

    def paused_archives():
        paths = archives()
        enumerated.set()
        assert resume.wait(4)
        return paths

    monkeypatch.setattr(backups, 'delete', admitted_delete)
    monkeypatch.setattr(backups, 'archives', paused_archives)
    with ThreadPoolExecutor() as requests:
        deletion = requests.submit(client.delete, '/api/backups/' + old)
        try:
            assert accepted.wait(4)
            creation = client.post('/api/backups', json={'password': PASSWORD})
            assert creation.status_code == 202 and deleting.wait(4)
            acquired = backups.archive_lock.acquire(blocking=False)
            if acquired:
                backups.archive_lock.release()
            assert not acquired
        finally:
            resume.set()
        assert deletion.result(timeout=4).status_code == 204
    assert finish(client, creation.json()['id'])['status'] == 'ready'


def test_snapshot_rejects_writes(upload, client, application):
    item = upload().json()
    application.state.store.snapshotting = True
    try:
        assert client.post('/api/configs/' + item['id'] + '/disable').status_code == 503
        assert client.get('/api/status').json()['snapshotting']
    finally:
        application.state.store.snapshotting = False


def test_backup_disk_failure(upload, client, application, monkeypatch):
    upload()
    from collections import namedtuple
    import app.backups as module
    monkeypatch.setattr(module.shutil, 'disk_usage', lambda _: namedtuple('Usage','total used free')(1,1,0))
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, ident)['error_code'] == 'disk_space'
    assert client.get(f'/api/backups/{ident}/download').status_code == 409
    assert not application.state.store.snapshotting


def test_backup_concurrency_and_restart(upload, client, application, monkeypatch):
    import threading
    from app.backups import Backups
    import app.backups as module
    upload()
    entered, release = threading.Event(), threading.Event()
    original = module.encrypt
    def paused(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(module, 'encrypt', paused)
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    try:
        assert entered.wait(5)
        assert client.post('/api/backups', json={'password': PASSWORD}).status_code == 429
        assert upload(name='after snapshot').status_code == 201
    finally:
        release.set()
    assert finish(client, ident)['status'] == 'ready'
    store = application.state.store
    with store.db.connect() as con:
        con.execute("INSERT INTO backup_jobs(id,status,created_at) VALUES ('interrupted','encrypting','now')")
    leftover = application.state.backups.root / '.work-interrupted'
    leftover.mkdir()
    restarted = Backups(store)
    try:
        assert restarted.get('interrupted')['error_code'] == 'interrupted'
        assert not leftover.exists()
    finally:
        restarted.close()


@pytest.mark.parametrize('kind', ['traversal', 'absolute', 'symlink', 'duplicate', 'oversized'])
def test_authenticated_malicious_archive(tmp_path, kind):
    import io
    import tarfile
    tarpath = tmp_path / 'malicious.tar.gz'
    with tarfile.open(tarpath, 'w:gz') as tar:
        name = {'traversal':'../escape','absolute':'/escape'}.get(kind, 'manifest.json')
        entry = tarfile.TarInfo(name)
        if kind == 'symlink':
            entry.type = tarfile.SYMTYPE; entry.linkname = '/etc/passwd'
            tar.addfile(entry)
        else:
            content = b'x' * (2048 if kind == 'oversized' else 1)
            entry.size = len(content)
            tar.addfile(entry, io.BytesIO(content))
            if kind == 'duplicate': tar.addfile(entry, io.BytesIO(content))
    encrypted = tmp_path / 'malicious.mcmbackup'
    encrypt(tarpath, encrypted, PASSWORD, 1024**2)
    with pytest.raises(Exception):
        unpack_verified(encrypted, PASSWORD, tmp_path / 'output', 1024 if kind == 'oversized' else 1024**2)
    assert not (tmp_path / 'escape').exists()


def test_rollback_failure_recovers(settings, tmp_path, monkeypatch):
    from app.errors import AppError
    store = Store(settings)
    source = tmp_path / 'input.yaml'; source.write_bytes(b'v: 1\n')
    item = store.create(source, 'one.yaml', 'one')
    source.write_bytes(b'v: 2\n'); store.replace(item['id'], source, 'two.yaml')
    monkeypatch.setattr(store, '_publish', lambda _: (_ for _ in ()).throw(OSError()))
    with pytest.raises(AppError): store.rollback(item['id'], 1, 2)
    store.close()
    restored = Store(settings)
    try:
        assert restored.preview(item['id']) == b'v: 1\n'
        assert restored.versions(item['id'])[0]['source_version'] == 1
    finally: restored.close()


def test_schema_one_migration(settings, tmp_path):
    from app.database import SCHEMA
    settings.data_dir.mkdir(); (settings.data_dir / 'db').mkdir()
    with sqlite3.connect(settings.data_dir / 'db/manager.sqlite3') as con:
        con.executescript(SCHEMA)
    store = Store(settings)
    try:
        with store.db.connect() as con:
            assert con.execute('PRAGMA user_version').fetchone()[0] == 2
    finally: store.close()


def test_reads_complete_while_snapshot_copy_is_paused(upload, client, monkeypatch):
    import threading
    import app.backups as module
    item = upload().json()
    base = '/api/configs/' + item['id']
    copying, proceed = threading.Event(), threading.Event()
    copy = module.atomic_copy
    def paused_copy(*args):
        copying.set()
        assert proceed.wait(5)
        return copy(*args)
    monkeypatch.setattr(module, 'atomic_copy', paused_copy)
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    try:
        assert copying.wait(5)
        assert client.get('/api/status').json()['snapshotting']
        for path in ['/api/configs', base, base + '/versions', base + '/preview', base + '/versions/1/preview']:
            assert client.get(path).status_code == 200
        assert client.post(base + '/subscription-link').status_code == 200
    finally:
        proceed.set()
    assert finish(client, ident)['status'] == 'ready'
