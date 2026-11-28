from tests.helpers import link, revision
import base64
import hashlib
import json
import os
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


def test_analyzed_database_backup_round_trip(upload, client, application, tmp_path):
    old, current = b'v: one\r\n', b'v: two\n'
    cid = upload(old).json()['id']
    base = '/api/configs/' + cid
    assert client.put(base + '/content', params={'expected_current_version': 1},
                      files={'file': ('new.yaml', current)}).status_code == 200
    with application.state.store.db.connect() as con:
        con.execute('ANALYZE')
        original_token, = con.execute('SELECT token FROM configs WHERE id=?', (cid,)).fetchone()
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    row = finish(client, ident)
    assert row['status'] == 'ready'
    archive = tmp_path / 'download'
    response = client.get(f'/api/backups/{ident}/download')
    assert response.status_code == 200
    assert len(response.content) == int(response.headers['content-length']) == row['size']
    assert hashlib.sha256(response.content).hexdigest() == row['sha256']
    archive.write_bytes(response.content)
    for action in (unpack_verified, prepare):
        target = tmp_path / action.__name__
        assert action(archive=archive, destination=target, password=PASSWORD, limit=1024**3)['versions'] == 2
        versions = target / 'private' / cid / 'versions'
        assert (versions / '1.yaml').read_bytes() == old
        assert (versions / '2.yaml').read_bytes() == current
        with sqlite3.connect(target / 'db/manager.sqlite3') as con:
            assert not con.execute("SELECT name FROM sqlite_schema WHERE name GLOB 'sqlite_stat*'").fetchall()
            token, = con.execute('SELECT token FROM configs WHERE id=?', (cid,)).fetchone()
            assert (token == original_token) == (action is unpack_verified)
    with application.state.store.db.connect() as con:
        assert con.execute("SELECT 1 FROM sqlite_stat1").fetchone()


@pytest.mark.parametrize('ddl', [
    'CREATE TABLE sqliteXstat1(tbl,idx,stat)',
    'CREATE VIEW unexpected AS SELECT name FROM configs',
    'CREATE TRIGGER unexpected AFTER INSERT ON configs BEGIN SELECT 1; END',
])
def test_extra_objects_fail_backup(client, application, ddl):
    with application.state.store.db.connect() as con:
        con.execute(ddl)
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, ident)['status'] == 'failed'
    assert client.get(f'/api/backups/{ident}/download').status_code == 409


@pytest.mark.parametrize('phase', ['after_copy', 'tar_read'])
def test_backup_rejects_changed_snapshot_bytes(upload, client, application, monkeypatch, phase):
    import tarfile
    raw = b'v: one\n'
    cid = upload(raw).json()['id']
    jobs = application.state.backups
    changed = []
    def change():
        path, = jobs.root.glob(f'.work-*/snapshot/private/{cid}/versions/1.yaml')
        path.write_bytes(b'v: two\n')
        changed.append(path)
    if phase == 'after_copy':
        copy = jobs._snapshot
        def alter_copy(*args):
            quota = copy(*args)
            change()
            return quota
        monkeypatch.setattr(jobs, '_snapshot', alter_copy)
    else:
        add = tarfile.TarFile.addfile
        def alter_on_read(tar, member, fileobj=None):
            if member.name.endswith('.yaml'):
                change()
            return add(tar, member, fileobj)
        monkeypatch.setattr(tarfile.TarFile, 'addfile', alter_on_read)
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    jobs.pool.submit(lambda: None).result(timeout=10)
    row, = client.get('/api/backups').json()['items']
    assert changed and row['status'] == 'failed' and not row.get('can_reverify')
    assert client.get(f'/api/backups/{ident}/download').status_code == 409
    assert not list(jobs.root.glob('*.mcmbackup')) and not list(jobs.root.glob('.work-*'))
    assert application.state.store.preview(cid) == raw


@pytest.mark.parametrize('phase', ['gzip', 'ciphertext'])
def test_backup_rejects_corruption_before_registration(upload, client, application, monkeypatch, phase):
    import app.backups as module

    assert upload().status_code == 201
    jobs = application.state.backups
    original_encrypt = module.encrypt
    injected = []

    def flip_last_byte(name, directory):
        with module.open_at(directory, name, 'r+b') as stream:
            size = stream.seek(-1, os.SEEK_END) + 1
            byte, = stream.read(1)
            stream.seek(-1, os.SEEK_END)
            stream.write(bytes([byte ^ 1]))
            assert stream.tell() == size
        injected.append(name)

    def corrupt(source, destination, password, limit, directory):
        if phase == 'gzip':
            flip_last_byte(source, directory)
        result = original_encrypt(source, destination, password, limit, directory)
        if phase == 'ciphertext':
            flip_last_byte(destination, directory)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(module, 'encrypt', corrupt)
        created = client.post('/api/backups', json={'password': PASSWORD})
        assert created.status_code == 202
        ident = created.json()['id']
        jobs.pool.submit(lambda: None).result(timeout=10)

    assert injected == ['archive.tar.gz' if phase == 'gzip' else 'encrypted']
    assert_backup_rejected_and_retry(client, jobs, ident)


@pytest.mark.parametrize('phase', ['truncate_during_read', 'replace_at_rename', 'change_at_registration'])
def test_backup_rejects_changed_archive_at_publication(upload, client, application, monkeypatch, phase):
    import app.backups as module

    # Keep at least two chunks of ciphertext on disk for the readback test.
    data = b'value: ' + base64.b64encode(os.urandom(2 * module.CHUNK)) + b'\n'
    assert upload(data).status_code == 201
    jobs = application.state.backups
    injected = []

    read = module.HashingStream.read
    def truncate_after_first_chunk(reader, size):
        block = read(reader, size)
        if reader.stream.name == 'encrypted' and not injected:
            path, = jobs.root.glob('.work-*/encrypted')
            assert len(block) == module.CHUNK < path.stat().st_size
            os.truncate(path, len(block))
            injected.append(phase)
        return block

    rename = os.replace
    def replace_source(src, dst, **kwargs):
        if src == 'encrypted':
            directory = kwargs['src_dir_fd']
            with module.open_at(directory, src, 'rb') as original, module.open_at(directory, 'copy', 'xb') as copy:
                copy.write(original.read())
            rename('copy', src, src_dir_fd=directory, dst_dir_fd=directory)
            injected.append(phase)
        return rename(src, dst, **kwargs)

    update = jobs.update
    def change_published(ident, state, **values):
        if state == 'ready':
            with module.open_at(values['volume'], ident + '.mcmbackup', 'r+b') as archive:
                byte, = archive.read(1)
                archive.seek(0)
                archive.write(bytes([byte ^ 1]))
            injected.append(phase)
        return update(ident, state, **values)

    with monkeypatch.context() as patch:
        if phase == 'truncate_during_read':
            patch.setattr(module.HashingStream, 'read', truncate_after_first_chunk)
        elif phase == 'replace_at_rename':
            patch.setattr(os, 'replace', replace_source)
        else:
            patch.setattr(jobs, 'update', change_published)
        created = client.post('/api/backups', json={'password': PASSWORD})
        assert created.status_code == 202
        ident = created.json()['id']
        jobs.pool.submit(lambda: None).result(timeout=10)

    assert injected == [phase]
    assert_backup_rejected_and_retry(client, jobs, ident)


def assert_backup_rejected_and_retry(client, jobs, ident):
    row = client.get('/api/backups/' + ident).json()
    assert (row['status'], row['error_code']) == ('failed', 'storage_error')
    assert row['size'] == 0 and row['sha256'] is None
    assert client.get(f'/api/backups/{ident}/download').status_code == 409
    assert not list(jobs.root.glob('*.mcmbackup')) and not list(jobs.root.glob('.work-*'))
    retry = client.post('/api/backups', json={'password': PASSWORD})
    assert retry.status_code == 202 and finish(client, retry.json()['id'])['status'] == 'ready'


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


@pytest.mark.skipif(os.geteuid() == 0, reason='root can traverse a mode-000 backup directory')
def test_unsearchable_backup_directory_does_not_strand_job(client, application):
    backups = application.state.backups
    backups.root.chmod(0)
    try:
        created = client.post('/api/backups', json={'password': PASSWORD})
        assert created.status_code == 503
        with backups.store.db.connect() as con:
            assert not con.execute('SELECT 1 FROM backup_jobs').fetchone()
    finally:
        backups.root.chmod(0o700)
    retry = client.post('/api/backups', json={'password': PASSWORD})
    assert retry.status_code == 202 and finish(client, retry.json()['id'])['status'] == 'ready'


@pytest.mark.parametrize('fail_registration', [False, True])
def test_cleanup_failure_cannot_strand_accepted_backup(client, application, monkeypatch, fail_registration):
    import errno

    backups = application.state.backups
    update, unlink = backups.update, os.unlink
    registrations = []
    def fail_publication(ident, state, **values):
        if state == 'ready':
            raise OSError(errno.ENOSPC, 'injected')
        if state == 'failed':
            registrations.append(values['error_code'])
            if fail_registration and len(registrations) == 1:
                raise sqlite3.OperationalError('injected')
        update(ident, state, **values)

    def refuse_cleanup(path, **kwargs):
        if str(path).endswith('.mcmbackup') and kwargs.get('dir_fd') is not None:
            raise PermissionError('injected')
        return unlink(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(backups, 'update', fail_publication)
        patch.setattr(os, 'unlink', refuse_cleanup)
        created = client.post('/api/backups', json={'password': PASSWORD})
        assert created.status_code == 202
        ident = created.json()['id']
        backups.pool.submit(lambda: None).result(timeout=5)
    row = backups.get(ident)
    assert registrations == ['disk_space'] * (2 if fail_registration else 1)
    assert (row['status'], row['error_code']) == ('failed', 'disk_space')
    remaining = (backups.root / (ident + '.mcmbackup')).stat().st_size
    assert remaining > 0 and client.get('/api/backups').json()['used_bytes'] == remaining
    assert client.get(f'/api/backups/{ident}/download').status_code == 409
    assert client.delete('/api/backups/' + ident).status_code == 204
    assert client.get('/api/backups').json()['used_bytes'] == 0
    retry = client.post('/api/backups', json={'password': PASSWORD})
    assert retry.status_code == 202 and finish(client, retry.json()['id'])['status'] == 'ready'


@pytest.mark.skipif(os.geteuid() == 0, reason='requires directory permissions to be enforced')
def test_delete_retries_cleanup_of_plaintext_snapshot(client, upload, application, monkeypatch, caplog):
    import app.backups as module

    ident = upload(b'profile: fixture\n').json()['id']
    backups = application.state.backups
    encrypt = module.encrypt
    def lose_access(archive, destination, password, limit, workspace):
        assert os.stat(archive, dir_fd=workspace).st_size > 0
        backups.root.chmod(0)
        return encrypt(archive, destination, password, limit, workspace)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(module, 'encrypt', lose_access)
            created = client.post('/api/backups', json={'password': PASSWORD})
            assert created.status_code == 202
            job = created.json()['id']
            url = '/api/backups/' + job
            backups.pool.submit(lambda: None).result(timeout=5)
        assert f'backup_work_cleanup_failed job_id={job}' in caplog.text
        assert client.delete(url).status_code == 503
        row = client.get(url).json()
        assert (row['status'], row['error_code']) == ('failed', 'storage_error')
    finally:
        backups.root.chmod(0o700)
    work = backups.root / ('.work-' + job)
    assert (work / 'snapshot/db/manager.sqlite3').is_file() and (work / 'archive.tar.gz').is_file()
    assert (work / 'snapshot/private' / ident / 'versions/1.yaml').read_bytes() == b'profile: fixture\n'
    assert client.delete(url).status_code == 204
    assert not work.exists() and not (backups.root / (job + '.mcmbackup')).exists()
    retry = client.post('/api/backups', json={'password': PASSWORD})
    assert retry.status_code == 202 and finish(client, retry.json()['id'])['status'] == 'ready'


@pytest.mark.parametrize('top_level_link', [True, False])
def test_deleting_job_preserves_work_link_targets(client, application, tmp_path, top_level_link):
    backups = application.state.backups
    job = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    backups.pool.submit(lambda: None).result(timeout=5)
    outside = tmp_path / 'other'
    outside.mkdir()
    evidence = outside / 'keep'
    evidence.write_bytes(b'keep')
    work = backups.root / ('.work-' + job)
    if top_level_link:
        work.symlink_to(outside)
    else:
        work.mkdir()
        (work / 'snapshot').symlink_to(outside)
    assert client.delete('/api/backups/' + job).status_code == 204
    assert not os.path.lexists(work) and evidence.read_bytes() == b'keep'


def test_delete_and_worker_serialize_plaintext_cleanup(client, application, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    backups = application.state.backups
    other = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    backups.pool.submit(lambda: None).result(timeout=5)
    other_archive = backups.root / (other + '.mcmbackup')
    original = other_archive.read_bytes()
    entered, resume, deleting = threading.Event(), threading.Event(), threading.Event()
    remove_work, delete = backups._remove_work, backups.delete
    def pause_worker(directory, ident):
        if not entered.is_set():
            entered.set()
            assert resume.wait(5)
        remove_work(directory, ident)

    def observed_delete(ident):
        deleting.set()
        return delete(ident)

    monkeypatch.setattr(backups, '_remove_work', pause_worker)
    monkeypatch.setattr(backups, 'delete', observed_delete)
    job = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    url = '/api/backups/' + job
    with ThreadPoolExecutor() as requests:
        try:
            assert entered.wait(5) and client.get(url).json()['status'] == 'ready'
            deletion = requests.submit(client.delete, url)
            assert deleting.wait(5) and not deletion.done()
            assert (backups.root / ('.work-' + job) / 'snapshot').is_dir()
        finally:
            resume.set()
        assert deletion.result(timeout=5).status_code == 204
    assert client.get(url).status_code == 404
    assert not (backups.root / ('.work-' + job)).exists()
    assert not (backups.root / (job + '.mcmbackup')).exists()
    assert other_archive.read_bytes() == original and backups.get(other)['status'] == 'ready'


@pytest.mark.skipif(os.geteuid() == 0, reason='requires directory permissions to be enforced')
def test_old_job_can_retry_partial_cleanup_after_restart(client, application, monkeypatch):
    from contextlib import closing
    from app.backups import Backups

    backups = application.state.backups
    job = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    backups.pool.submit(lambda: None).result(timeout=5)
    backups.update(job, 'failed', error_code='disk_space')
    work = backups.root / ('.work-' + job)
    work.mkdir()
    (work / 'snapshot').write_bytes(b'fixture')
    work.chmod(0)
    try:
        with closing(Backups(backups.store)) as reopened:
            assert reopened.get(job)['error_code'] == 'disk_space'
    finally:
        work.chmod(0o700)
    archive = backups.root / (job + '.mcmbackup')
    unlink = os.unlink
    def fail_archive_unlink(name, **kwargs):
        if name == archive.name:
            raise PermissionError('injected')
        return unlink(name, **kwargs)

    url = '/api/backups/' + job
    with monkeypatch.context() as patch:
        patch.setattr(os, 'unlink', fail_archive_unlink)
        assert client.delete(url).status_code == 503
    assert not work.exists() and archive.exists() and backups.get(job)['error_code'] == 'disk_space'
    assert client.delete(url).status_code == 204
    assert not archive.exists() and client.get(url).status_code == 404


def test_accepted_archive_delete_during_quota_accounting(client, application, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    backups = application.state.backups
    old = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, old)['status'] == 'ready'
    delete, listdir = backups.delete, os.listdir
    accepted, enumerated = threading.Event(), threading.Event()
    deleting, resume = threading.Event(), threading.Event()

    def admitted_delete(ident):
        accepted.set()
        assert enumerated.wait(4)
        deleting.set()
        return delete(ident)

    def paused_listdir(directory):
        names = listdir(directory)
        if old + '.mcmbackup' in names:
            enumerated.set()
            assert resume.wait(4)
        return names

    monkeypatch.setattr(backups, 'delete', admitted_delete)
    monkeypatch.setattr(os, 'listdir', paused_listdir)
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


def test_reads_complete_while_snapshot_copy_is_paused(upload, client, application, monkeypatch):
    import threading
    jobs = application.state.backups
    item = upload().json()
    base = '/api/configs/' + item['id']
    copying, proceed = threading.Event(), threading.Event()
    copy = jobs._copy_version
    def paused_copy(*args):
        copying.set()
        assert proceed.wait(5)
        return copy(*args)
    monkeypatch.setattr(jobs, '_copy_version', paused_copy)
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
