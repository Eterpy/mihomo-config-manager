"""Identical content must not create versions or consume history slots."""
from dataclasses import replace
from contextlib import closing
import os
import subprocess
import sys

import pytest

from app.backups import Backups, unpack_verified
from app.errors import AppError
from app.services import Store
from tests.test_backups import PASSWORD, finish
from tests.test_tokens import published

A, B = b"rules: [A]\n", b"rules: [B]\n"


@pytest.mark.skipif(os.geteuid() == 0, reason='requires directory permissions to be enforced')
@pytest.mark.parametrize('action', ['upload', 'rollback'])
def test_unreadable_public_copy_falls_back_to_history(settings, tmp_path, action):
    source = tmp_path / 'fixture.yaml'
    source.write_bytes(A)
    with closing(Store(settings)) as store:
        ident = store.create(source, source.name, 'example')['id']
        link = store.subscription_url(ident)
        for content in (B, A):
            source.write_bytes(content)
            store.replace(ident, source, source.name)
        old = store.private / ident / 'versions/3.yaml'
        old.write_bytes(b'corrupt')
        store.published.chmod(0)
        try:
            with pytest.raises(AppError) as error:
                if action == 'rollback':
                    store.rollback(ident, 2, 3)
                else:
                    source.write_bytes(B)
                    store.replace(ident, source, source.name, expected_current_version=3)
            assert error.value.status == 503 and store.failed
            assert old.read_bytes() == A and store.get(ident)['status'] == 'pending'
            assert store.get(ident)['version'] == 4
        finally:
            store.published.chmod(0o755)
    with closing(Store(settings)) as reopened:
        assert reopened.ready and reopened.get(ident)['status'] == 'ready'
        assert reopened.subscription_url(ident) == link
        assert reopened.version_preview(ident, 3) == A
        assert reopened.preview(ident) == next(reopened.published.iterdir()).read_bytes() == B
        assert [r['version'] for r in reopened.versions(ident)] == [4, 3, 2, 1]
        with closing(Backups(reopened)) as backups:
            job = backups.create(PASSWORD)['id']
            backups.pool.submit(lambda: None).result(timeout=5)
            assert backups.get(job)['status'] == 'ready'
            assert unpack_verified(backups.root / (job + '.mcmbackup'), PASSWORD, tmp_path / 'verified')['versions'] == 4


@pytest.mark.skipif(os.geteuid() == 0, reason='requires directory permissions to be enforced')
@pytest.mark.parametrize('fault', ['directory', 'file'])
def test_unreadable_only_candidate_allows_retry(client, application, upload, fault):
    store = application.state.store
    item = upload(A).json()
    other = upload(B, 'other.yaml').json()
    ident = item['id']
    old = store.private / ident / 'versions/1.yaml'
    old.write_bytes(b'damaged')
    public = published(store, item)
    target = store.published if fault == 'directory' else public
    target.chmod(0)
    try:
        result = put(client, ident, B, 1)
        assert result.status_code == 503 and '重试' in result.json()['detail']
        assert not store.failed and store.get(ident) == item
        assert old.read_bytes() == b'damaged' and not (store.root / 'quarantine').exists()
        assert store.rename(other['id'], 'renamed')['name'] == 'renamed'
        with store.db.connect() as con:
            assert not con.execute('SELECT 1 FROM operations').fetchone()
    finally:
        target.chmod(0o755 if fault == 'directory' else 0o644)
    assert put(client, ident, B, 1).status_code == 200 and old.read_bytes() == A


@pytest.mark.skipif(os.geteuid() == 0, reason='requires file permissions to be enforced')
def test_history_repair_replaces_unreadable_public_file(client, application, upload):
    store = application.state.store
    item = upload(A).json()
    ident = item['id']
    assert put(client, ident, B, 1).status_code == 200
    assert put(client, ident, A, 2).status_code == 200
    (store.private / ident / 'versions/3.yaml').unlink()
    public = published(store, item)
    public.chmod(0)
    result = put(client, ident, B, 3)
    assert result.status_code == 200 and result.json()['version'] == 4
    assert store.version_preview(ident, 3) == A and public.read_bytes() == B


def put(client, item_id, data, version):
    return client.put(f"/api/configs/{item_id}/content?expected_current_version={version}",
                      files={"file": ("x.yaml", data)})


def versions(client, item_id):
    return client.get(f"/api/configs/{item_id}/versions").json()


def test_identical_upload_creates_no_version(upload, client, application):
    store = application.state.store
    item = upload(A).json()
    link = client.post(f"/api/configs/{item['id']}/subscription-link").json()["subscription_url"]
    public = store.published / (link.split("/")[-2] + ".yaml")
    before = public.stat()
    response = put(client, item["id"], A, 1)
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "unchanged" and body["detail"] == "文件内容相同，未生成新版本"
    assert body["current"] == item
    # Nothing changed: metadata, revision, history, private files or the published copy.
    assert client.get(f"/api/configs/{item['id']}").json() == item
    assert [v["version"] for v in versions(client, item["id"])] == [1]
    assert {p.name for p in (store.private / item["id"] / "versions").iterdir()} == {"1.yaml"}
    assert public.stat().st_ino == before.st_ino and public.stat().st_mtime_ns == before.st_mtime_ns
    assert not list(store.incoming.iterdir())
    assert store.ready and not store.failed


def test_identical_upload_keeps_history_slots(upload, client, application):
    store = application.state.store
    store.settings = replace(store.settings, history_versions=1)
    item = upload(A).json()
    assert put(client, item["id"], B, 1).status_code == 200
    for _ in range(3):
        assert put(client, item["id"], B, 2).json()["code"] == "unchanged"
    history = versions(client, item["id"])
    assert [v["version"] for v in history] == [2, 1]
    assert client.get(f"/api/configs/{item['id']}/versions/1/preview").content == A


def test_content_matching_history_is_still_allowed(upload, client, application):
    item = upload(A).json()
    assert put(client, item["id"], B, 1).status_code == 200
    again = put(client, item["id"], A, 2)
    assert again.status_code == 200 and again.json()["version"] == 3
    history = versions(client, item["id"])
    assert history[0]["sha256"] == history[2]["sha256"] and history[0]["source_version"] is None
    assert published(application.state.store, item).read_bytes() == A


def test_byte_level_change_is_a_new_version(upload, client):
    item = upload(A).json()
    response = put(client, item["id"], A.replace(b"\n", b"\r\n"), 1)
    assert response.status_code == 200 and response.json()["version"] == 2


def test_stale_revision_reported_before_unchanged(upload, client):
    item = upload(A).json()
    assert put(client, item["id"], B, 1).status_code == 200
    stale = put(client, item["id"], B, 1)
    assert stale.status_code == 409 and stale.json()["code"] == "stale"


def test_rollback_to_identical_content_is_rejected(upload, client):
    item = upload(A).json()
    base = f"/api/configs/{item['id']}"
    put(client, item["id"], B, 1)
    put(client, item["id"], A, 2)
    response = client.post(base + "/versions/1/rollback", json={"expected_current_version": 3})
    assert response.status_code == 409 and response.json()["code"] == "unchanged"
    assert client.get(base).json()["version"] == 3
    rolled = client.post(base + "/versions/2/rollback", json={"expected_current_version": 3})
    assert rolled.status_code == 200 and rolled.json()["version"] == 4
    assert versions(client, item["id"])[0]["source_version"] == 2


@pytest.mark.parametrize('fault', ['missing', 'corrupt', 'symlink', 'directory'])
def test_upload_identical_bytes_repairs_current_file(upload, client, application, fault, tmp_path):
    item = upload(A).json()
    store = application.state.store
    path = store.private / item['id'] / 'versions/1.yaml'
    path.unlink()
    other = tmp_path / 'outside.yml'
    other.write_bytes(B)
    if fault == 'corrupt':
        path.write_bytes(B)
    elif fault == 'symlink':
        path.symlink_to(other)
    elif fault == 'directory':
        path.mkdir()
        (path / 'preserve').write_bytes(B)
    response = put(client, item['id'], A, 1)
    assert response.status_code == 200 and response.json()['version'] == 2
    assert not path.is_symlink() and path.read_bytes() == A and other.read_bytes() == B
    if fault == 'missing':
        assert not (store.root / 'quarantine').exists()
    elif fault == 'corrupt':
        saved, = (store.root / 'quarantine').rglob('1.yaml')
        assert saved.read_bytes() == B
    elif fault == 'symlink':
        saved, = (store.root / 'quarantine').rglob('1.yaml')
        assert saved.is_symlink() and saved.readlink() == other
    else:
        saved, = (store.root / 'quarantine').rglob('preserve')
        assert saved.read_bytes() == B
    store.recover()
    assert store.version_preview(item['id'], 1) == store.preview(item['id']) == A


def test_rollback_repairs_current_file_from_identical_history(upload, client, application):
    item = upload(A).json()
    ident = item['id']
    assert put(client, ident, B, 1).status_code == 200
    assert put(client, ident, A, 2).status_code == 200
    store = application.state.store
    (store.private / ident / 'versions/3.yaml').unlink()
    result = client.post(f'/api/configs/{ident}/versions/1/rollback', json={'expected_current_version': 3})
    assert result.status_code == 200 and result.json()['version'] == 4
    store.recover()
    assert store.version_preview(ident, 3) == store.preview(ident) == A


@pytest.mark.parametrize('damage', ['missing', 'corrupt'])
def test_unchanged_republishes_current_file(upload, client, application, damage):
    item = upload(A).json()
    path = published(application.state.store, item)
    if damage == 'missing':
        path.unlink()
    else:
        path.write_bytes(B)
    response = put(client, item['id'], A, 1)
    assert response.status_code == 409 and response.json()['code'] == 'unchanged'
    assert path.read_bytes() == A and len(versions(client, item['id'])) == 1


@pytest.mark.parametrize('action', ['enable', 'rotate-token'])
def test_publishing_change_refused_while_current_file_is_damaged(upload, client, application, action):
    store = application.state.store
    item = upload(A).json()
    base = f"/api/configs/{item['id']}"
    if action == 'enable':
        item = client.post(base + '/disable', params={'expected_updated_at': item['updated_at']}).json()
    link = client.post(base + '/subscription-link').json()['subscription_url']
    (store.private / item['id'] / 'versions/1.yaml').write_bytes(B)
    response = client.post(f'{base}/{action}', params={'expected_updated_at': item['updated_at']})
    assert response.status_code == 409 and response.json()['code'] == 'current_invalid'
    # Nothing was committed and the store keeps accepting writes, including the repair.
    assert client.get(base).json() == item
    assert client.post(base + '/subscription-link').json()['subscription_url'] == link
    assert store.ready and not store.failed
    with store.db.connect() as con:
        assert not con.execute('SELECT 1 FROM operations').fetchone()
    if action == 'rotate-token':
        assert published(store, item).read_bytes() == A
    repaired = put(client, item['id'], A, 1)
    assert repaired.status_code == 200 and repaired.json()['version'] == 2
    done = client.post(f'{base}/{action}', params={'expected_updated_at': repaired.json()['updated_at']})
    assert done.status_code == 200 and done.json()['enabled']
    assert published(store, done.json()).read_bytes() == A
    if action == 'rotate-token':
        assert client.post(base + '/subscription-link').json()['subscription_url'] != link


@pytest.mark.parametrize('action', ['disable', 'delete'])
def test_withdrawing_change_allowed_while_current_file_is_damaged(upload, client, application, action):
    store = application.state.store
    item = upload(A).json()
    base = f"/api/configs/{item['id']}"
    (store.private / item['id'] / 'versions/1.yaml').write_bytes(B)
    revision = {'expected_updated_at': item['updated_at']}
    if action == 'delete':
        assert client.delete(base, params=revision).status_code == 204
    else:
        assert client.post(base + '/disable', params=revision).status_code == 200
    assert store.ready and not store.failed
    assert not list(store.published.iterdir())


@pytest.mark.parametrize('action', ['upload', 'rollback'])
def test_repair_before_retaining_old_version(upload, client, application, tmp_path, action):
    store = application.state.store
    item = upload(A).json()
    ident = item['id']
    base = f'/api/configs/{ident}'
    current = 1
    if action == 'rollback':
        assert put(client, ident, B, 1).status_code == 200
        assert put(client, ident, A, 2).status_code == 200
        current = 3
        published(store, item).write_bytes(B)
    old = store.private / ident / f'versions/{current}.yaml'
    old.write_bytes(B)
    if action == 'upload':
        response = put(client, ident, B, current)
    else:
        response = client.post(base + '/versions/2/rollback', json={'expected_current_version': 3})
    assert response.status_code == 200 and response.json()['version'] == current + 1
    assert client.get(base + f'/versions/{current}/preview').content == A
    assert client.get(base + '/preview').content == published(store, item).read_bytes() == B
    saved, = (store.root / 'quarantine').rglob(old.name)
    assert saved.read_bytes() == B
    job = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, job)['status'] == 'ready'
    restored = tmp_path / 'verified'
    unpack_verified(application.state.backups.root / (job + '.mcmbackup'), PASSWORD, restored)
    assert (restored / old.relative_to(store.root)).read_bytes() == A


@pytest.mark.parametrize('public_damage', ['wrong-hash', 'link', 'missing', 'disabled'])
def test_missing_repair_source_preserves_evidence(upload, client, application, tmp_path, public_damage):
    store = application.state.store
    item = upload(A).json()
    ident = item['id']
    base = f'/api/configs/{ident}'
    link = store.subscription_url(ident)
    public = published(store, item)
    if public_damage == 'disabled':
        item = client.post(base + '/disable', params={'expected_updated_at': item['updated_at']}).json()
        # Even a leftover valid public copy is ineligible after the configuration was disabled.
        public.write_bytes(A)
    elif public_damage == 'wrong-hash':
        public.write_bytes(B)
    else:
        public.unlink()
        if public_damage == 'link':
            outside = tmp_path / 'outside'
            outside.write_bytes(A)
            public.symlink_to(outside)
    old = store.private / ident / 'versions/1.yaml'
    old.write_bytes(B)
    response = put(client, ident, B, 1)
    assert response.status_code == 409 and response.json()['code'] == 'current_invalid'
    assert '版本 1' in response.json()['detail']
    assert client.get(base).json() == item and store.subscription_url(ident) == link
    assert old.read_bytes() == B and list(old.parent.iterdir()) == [old]
    assert not (store.root / 'quarantine').exists()
    if public_damage == 'link':
        assert public.is_symlink() and outside.read_bytes() == A
    elif public_damage == 'missing':
        assert not public.exists()
    else:
        assert public.read_bytes() == (A if public_damage == 'disabled' else B)
    assert upload(B, 'other.yaml').status_code == 201
    assert put(client, ident, A, 1).status_code == 200


@pytest.mark.parametrize('fault,interruption', [
    ('directory', None), ('link', None), ('directory', 'after-commit'),
    ('directory', 'after-history-row-deleted'), ('directory', 'after-quarantine'),
])
def test_prune_damaged_version_after_commit(settings, tmp_path, monkeypatch, fault, interruption):
    settings = replace(settings, history_versions=0)
    source = tmp_path / 'sample.yaml'
    source.write_bytes(A)
    with closing(Store(settings)) as store:
        ident = store.create(source, source.name, 'sample')['id']
        old = store.private / ident / 'versions/1.yaml'
        old.unlink()
        if fault == 'directory':
            old.mkdir()
            (old / 'evidence').write_bytes(A)
        else:
            old.symlink_to(source)
        source.write_bytes(B)
        if interruption:
            quarantine = store._quarantine
            def interrupt(*args):
                if interruption == 'after-quarantine':
                    quarantine(*args)
                raise OSError('interrupted')
            monkeypatch.setattr(store, '_finish' if interruption == 'after-commit' else '_quarantine', interrupt)
            with pytest.raises(AppError) as error:
                store.replace(ident, source, source.name)
            assert error.value.status == 503 and store.get(ident)['status'] == 'pending'
            if interruption == 'after-history-row-deleted':
                # Also matches the old release's state after unlinking a directory failed.
                assert old.is_dir() and [v['version'] for v in store.versions(ident)] == [2]
        else:
            assert store.replace(ident, source, source.name)['version'] == 2
    with closing(Store(settings)) as reopened:
        assert reopened.get(ident)['status'] == 'ready'
        assert [v['version'] for v in reopened.versions(ident)] == [2]
        assert reopened.preview(ident) == B
        publication, = reopened.published.iterdir()
        assert publication.read_bytes() == B
        saved, = (reopened.root / 'quarantine').rglob('1.yaml')
        if fault == 'directory':
            assert (saved / 'evidence').read_bytes() == A
        else:
            assert saved.is_symlink() and saved.readlink() == source


def test_disabled_rotation_with_missing_file(upload, client, application):
    item = upload(A).json()
    store = application.state.store
    base = f"/api/configs/{item['id']}"
    disabled = client.post(base + '/disable', params={'expected_updated_at': item['updated_at']}).json()
    link = store.subscription_url(item['id'])
    (store.private / item['id'] / 'versions/1.yaml').unlink()
    rotated = client.post(base + '/rotate-token', params={'expected_updated_at': disabled['updated_at']})
    assert rotated.status_code == 200 and not rotated.json()['enabled']
    assert store.subscription_url(item['id']) != link and not list(store.published.iterdir())


@pytest.mark.parametrize('crash_before_commit', [False, True])
def test_zero_history_original_upload_survives_precommit_exit(settings, tmp_path, crash_before_commit):
    settings = replace(settings, history_versions=0)
    source = tmp_path / 'original.yaml'
    source.write_bytes(A)
    with closing(Store(settings)) as store:
        ident = store.create(source, source.name, 'sample')['id']
        link = store.subscription_url(ident)
    script = """
import os, sys
from pathlib import Path
from app import services
from app.settings import Settings

source, data = map(Path, sys.argv[1:3])
ident, simulate_crash = sys.argv[3:]
store = services.Store(Settings(data, 'fixture.cloudflareaccess.com', 'aud', history_versions=0))
old = store.private / ident / 'versions/1.yaml'
old.write_bytes(b'damaged fixture')
if simulate_crash == 'yes':
    copy_into = services.atomic_copy_into
    def exit_after_new_file(source, directory, name, mode):
        copy_into(source, directory, name, mode)
        if name == '2.yaml':
            os._exit(71)
    services.atomic_copy_into = exit_after_new_file
store.replace(ident, source, source.name, expected_current_version=1)
store.close()
"""
    result = subprocess.run([sys.executable, '-c', script, str(source), str(settings.data_dir), ident,
                             'yes' if crash_before_commit else 'no'], timeout=15)
    assert result.returncode == (71 if crash_before_commit else 0)
    with closing(Store(settings)) as reopened:
        version = 1 if crash_before_commit else 2
        assert reopened.ready and reopened.get(ident)['version'] == version
        assert [v['version'] for v in reopened.versions(ident)] == [version]
        assert reopened.preview(ident) == A and reopened.subscription_url(ident) == link
        publication, = reopened.published.iterdir()
        assert publication.read_bytes() == A
        evidence, = (reopened.root / 'quarantine').rglob('1.yaml')
        assert evidence.read_bytes() == b'damaged fixture'
