import hashlib
import json
import shutil
import threading
import time
from dataclasses import replace

import pytest

from app import edge
from app.errors import AppError, MissingDatabase
from app.restore_guard import token_fingerprint
from app.services import Store
from app.witness import read_json


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'fixture.yaml'
    path.write_bytes(b'proxies: []\n')
    return path


@pytest.mark.parametrize('action', ['rotate-token', 'disable', 'delete'])
def test_data_only_rollback_refused(settings, source, tmp_path, action):
    store = Store(settings)
    item = store.create(source, source.name, 'one')
    old, = store.published.iterdir()
    store.close()
    snapshot = tmp_path / 'snapshot'
    shutil.copytree(settings.data_dir, snapshot)
    store = Store(settings)
    store.change(item['id'], action)
    store.close()
    settings.data_dir.rename(tmp_path / 'newer')
    snapshot.rename(settings.data_dir)
    assert not old.exists()
    before = list(settings.published_dir.iterdir())
    with pytest.raises(MissingDatabase, match='Token 变更记录不一致'):
        Store(settings)
    assert list(settings.published_dir.iterdir()) == before and not old.exists()


@pytest.mark.parametrize('after_commit', [False, True])
def test_witness_interrupted_at_both_commit_boundaries(settings, source, monkeypatch, after_commit):
    store = Store(settings)
    item = store.create(source, source.name, 'one')
    write = store.witness.write

    def interrupt(committed, pending=None):
        if pending is not None:
            write(committed, pending)
        if (pending is None) == after_commit:
            raise OSError('injected')

    monkeypatch.setattr(store.witness, 'write', interrupt)
    with pytest.raises(AppError):
        store.change(item['id'], 'disable')
    assert read_json(store.witness.path)['pending']
    store.close()
    reopened = Store(settings)
    try:
        assert reopened.get(item['id'])['enabled'] == (not after_commit)
        with reopened.db.connect() as con:
            assert read_json(reopened.witness.path) == dict(format=1, committed=token_fingerprint(con), pending=None)
        assert bool(list(reopened.published.iterdir())) == (not after_commit)
    finally:
        reopened.close()


def test_legacy_first_use_and_content_changes(settings, source):
    store = Store(settings)
    item = store.create(source, source.name, 'one')
    store.close()
    # An older installation only has its database, private versions and public copies.
    store.published.rename(store.root / 'published')
    store.witness.path.unlink()
    store = Store(settings)
    try:
        assert not (store.root / 'published').exists()
        public, = store.published.iterdir()
        assert public.read_bytes() == source.read_bytes()
        before = store.witness.path.stat()
        store.rename(item['id'], 'two')
        source.write_bytes(b'rules: []\n')
        store.replace(item['id'], source, source.name)
        after = store.witness.path.stat()
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        assert after.st_mode & 0o777 == 0o600
        assert not store.edge.path.exists()
    finally:
        store.close()


@pytest.mark.parametrize('action', ['rotate-token', 'delete'])
def test_restart_after_replaying_legacy_revocation(settings, source, monkeypatch, action):
    store = Store(settings)
    row = store.create(source, source.name, 'upgrading')
    old_file, = store.published.iterdir()
    other = store.create(source, source.name, 'unaffected')

    def stop_before_replay(config_id):
        raise OSError('interrupted with pending intent')

    monkeypatch.setattr(store, '_finish', stop_before_replay)
    with pytest.raises(AppError):
        store.change(row['id'], action)
    store.close()
    legacy = settings.data_dir / 'published'
    store.published.rename(legacy)
    store.witness.path.unlink()
    assert (legacy / old_file.name).exists()

    finish = Store._finish
    def stop_after_replay(self, config_id):
        finish(self, config_id)
        with self.db.connect() as con:
            assert not con.execute('SELECT 1 FROM operations').fetchone()
        raise OSError('interrupted after replay')

    with monkeypatch.context() as patch:
        patch.setattr(Store, '_finish', stop_after_replay)
        with pytest.raises(OSError, match='after replay'):
            Store(settings)
    assert legacy.is_dir()
    reopened = Store(settings)
    try:
        assert reopened.ready and not legacy.exists()
        assert not old_file.exists()
        assert reopened.preview(other['id']) == source.read_bytes()
        ids = {item['id'] for item in reopened.list()}
        assert (row['id'] in ids) == (action == 'rotate-token')
        assert len(list(reopened.published.iterdir())) == len(ids)
    finally:
        reopened.close()


@pytest.mark.parametrize('fault', ['malformed', 'link', 'invalid-pending'])
def test_invalid_witness_stops_before_publication(settings, source, fault):
    store = Store(settings)
    store.create(source, source.name, 'one')
    store.close()
    path = store.witness.path
    if fault == 'link':
        path.unlink()
        path.symlink_to(source)
    elif fault == 'invalid-pending':
        data = read_json(path)
        path.write_text(json.dumps(dict(data, pending='invalid')))
    else:
        path.write_text('broken')
    public, = store.published.iterdir()
    public.unlink()
    with pytest.raises(MissingDatabase, match='Token 变更记录'):
        Store(settings)
    assert not public.exists()


@pytest.mark.parametrize('kind', ['nested', 'parent', 'same', 'link'])
def test_external_paths_checked(settings, tmp_path, kind):
    path = {'nested': settings.data_dir / 'pub', 'parent': tmp_path, 'same': settings.state_dir,
            'link': tmp_path / 'alias'}[kind]
    if kind == 'link':
        path.symlink_to(tmp_path / 'absent')
    with pytest.raises(ValueError):
        replace(settings, published_dir=path)


def enabled(settings):
    return replace(settings, edge_revocation_url=settings.public_base_url + '/__mcm/revocations',
                   edge_revocation_secret='local-test-key-' * 3)


@pytest.mark.parametrize('action', ['rotate-token', 'delete'])
@pytest.mark.parametrize('persisted', [False, True])
def test_edge_queue_and_intent_replay(settings, source, monkeypatch, action, persisted):
    monkeypatch.setattr(edge.EdgeRevocations, 'start', lambda self: None)
    settings = enabled(settings)
    store = Store(settings)
    item = store.create(source, source.name, 'one')
    old, = store.published.iterdir()
    enqueue = store.edge.enqueue

    def interrupt(token):
        assert not old.exists()
        if persisted:
            enqueue(token)
        raise OSError('interrupted before clearing intent')

    monkeypatch.setattr(store.edge, 'enqueue', interrupt)
    with pytest.raises(AppError):
        store.change(item['id'], action)
    store.close()
    store = Store(settings)
    try:
        assert list(read_json(store.edge.path)) == [hashlib.sha256(old.stem.encode()).hexdigest()]
        assert store.edge.path.stat().st_mode & 0o777 == 0o600
        assert old.stem not in store.edge.path.read_text() + str(store.edge.status())
        assert not old.exists()
    finally:
        store.close()


def test_edge_retry_is_independent_of_local_revocation(settings, source, monkeypatch):
    calls, sent = [], threading.Event()

    def send(settings, batch):
        calls.append(batch)
        if len(calls) == 1:
            raise OSError('offline')
        sent.set()
        return dict(added=0, total=len(batch), accepted=len(batch))

    monkeypatch.setattr(edge, 'signed_request', send)
    store = Store(enabled(settings))
    try:
        item = store.create(source, source.name, 'one')
        old, = store.published.iterdir()
        store.change(item['id'], 'disable')
        store.change(item['id'], 'enable')
        assert not store.edge.path.exists()
        store.change(item['id'], 'rotate-token')
        assert not old.exists()
        limit = time.monotonic() + 3
        while store.edge.status()['last_error'] is None and time.monotonic() < limit:
            time.sleep(.01)
        assert store.edge.status()['pending'] == 1
        assert read_json(store.edge.path)
        assert sent.wait(8)
    finally:
        store.close()
    assert calls[0] == calls[1] and read_json(store.edge.path) == {}
    assert store.edge.status()['last_success_at'] and not store.edge.status()['last_error']


def test_edge_settings_and_safe_status(settings, client):
    for url, secret in [('', 'k' * 32), (settings.public_base_url, ''), ('https://other.invalid/__mcm/revocations', 'k'*32),
                        (settings.public_base_url + '/__mcm/revocations', 'short')]:
        with pytest.raises(ValueError):
            replace(settings, edge_revocation_url=url, edge_revocation_secret=secret)
    assert not client.get('/api/status').json()['edge_revocation']['enabled']


def test_queued_after_completed_delete_survives_restart(settings, source, monkeypatch):
    settings = enabled(settings)
    with monkeypatch.context() as patch:
        patch.setattr(edge.EdgeRevocations, 'start', lambda self: None)
        store = Store(settings)
        item = store.create(source, source.name, 'one')
        old, = store.published.iterdir()
        store.change(item['id'], 'delete')
        with store.db.connect() as con:
            assert not con.execute('SELECT 1 FROM operations').fetchone()
        store.close()
    received = threading.Event()

    def confirm(settings, batch):
        assert batch == [hashlib.sha256(old.stem.encode()).hexdigest()]
        received.set()
        return dict(accepted=1, added=0, total=1)

    monkeypatch.setattr(edge, 'signed_request', confirm)
    reopened = Store(settings)
    try:
        assert received.wait(3)
    finally:
        reopened.close()
    assert read_json(reopened.edge.path) == {}


@pytest.mark.parametrize('response', [dict(added=0, total=2), dict(added=1, total=1, accepted=2)])
def test_incomplete_edge_acknowledgement_is_retried(settings, monkeypatch, response):
    queue = edge.EdgeRevocations(enabled(settings))
    settings.state_dir.mkdir()
    queue.enqueue('a' * 64)
    queue.enqueue('b' * 64)
    monkeypatch.setattr(edge, 'signed_request', lambda *_: response)
    queue.start()
    try:
        limit = time.monotonic() + 3
        while not queue.status()['last_error'] and time.monotonic() < limit:
            time.sleep(.01)
        assert queue.status()['last_error'] and queue.status()['pending'] == 2
        assert len(read_json(queue.path)) == 2
    finally:
        queue.close()


def test_migration_preserves_unrecognized_files(settings, source):
    store = Store(settings)
    store.create(source, source.name, 'example')
    store.close()
    marker = store.published / 'operator-notes'
    marker.write_bytes(b'keep')
    with pytest.raises(MissingDatabase, match='未识别'):
        Store(settings)
    assert marker.read_bytes() == b'keep'
