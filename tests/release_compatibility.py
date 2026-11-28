"""Exercise upgrade and both archive directions using the v0.4.1 source tag."""
from contextlib import closing
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

TAG = 'v0.4.1'
PASSWORD = 'fixture-archive-passphrase'
HISTORICAL = b'# fixture\r\nv: old\r\n'
CURRENT = b'v: current\n'


def exercise(action, root):
    from app.backups import Backups, unpack_verified
    from app.backup_cli import prepare
    from app.services import Store
    from app.settings import Settings

    assert Path(sys.modules['app'].__file__).resolve().parent == Path.cwd() / 'app'
    original = root / 'original-link'
    settings = Settings(root / 'data', 'fixture.cloudflareaccess.com', 'fixture')
    if action == 'create':
        source = root / 'fixture.yaml'
        with closing(Store(settings)) as store:
            source.write_bytes(HISTORICAL)
            item = store.create(source, source.name, 'fixture')
            source.write_bytes(CURRENT)
            store.replace(item['id'], source, source.name)
            original.write_text(store.subscription_url(item['id']))
            with store.db.connect() as con:
                con.execute('ANALYZE')
                assert con.execute('SELECT 1 FROM sqlite_stat1').fetchone()
            with closing(Backups(store)) as backups:
                ident = backups.create(PASSWORD)['id']
                backups.pool.submit(lambda: None).result(timeout=30)
                with backups.download(ident) as (stream, job):
                    assert job['status'] == 'ready'
                    (root / 'download.mcmbackup').write_bytes(stream.read())
        return
    if action == 'restore':
        archive = root / 'download.mcmbackup'
        assert unpack_verified(archive, PASSWORD, root / 'verify')['versions'] == 2
        settings = Settings(root / 'new-host/data', 'fixture.cloudflareaccess.com', 'fixture')
        prepare(archive, settings.data_dir, PASSWORD, 1024**3)
    with closing(Store(settings)) as store:
        item, = store.list()
        link = store.subscription_url(item['id'])
        assert (link == original.read_text()) == (action == 'upgrade')
        published, = store.published.iterdir()
        assert published.name == link.split('/')[-2] + '.yaml' and published.read_bytes() == CURRENT
        assert store.preview(item['id']) == CURRENT
        assert store.historical(item['id'], 1)[0].read_bytes() == HISTORICAL
        assert store.historical(item['id'], 2)[0].read_bytes() == CURRENT


def main():
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        tagged = root / TAG
        source = subprocess.check_output(['git', 'archive', TAG, 'app'], cwd=repo)
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(tagged, filter='data')
        def run(checkout, action, data):
            subprocess.run([sys.executable, __file__, action, data], cwd=checkout, check=True,
                           env={**os.environ, 'PYTHONPATH': str(checkout)})
        old, new = root / 'old', root / 'new'
        old.mkdir()
        new.mkdir()
        run(tagged, 'create', old)
        run(repo, 'upgrade', old)
        run(repo, 'restore', old)
        run(repo, 'create', new)
        run(tagged, 'restore', new)
        print('v0.4.1 upgrade and both archive directions passed, including links and both version payloads.')


if __name__ == '__main__':
    if len(sys.argv) == 1:
        main()
    else:
        exercise(sys.argv[1], Path(sys.argv[2]))
