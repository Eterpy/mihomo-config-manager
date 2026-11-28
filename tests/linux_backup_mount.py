"""Real bind mount transitions. Run via unshare --mount --propagation private."""
from contextlib import closing
from pathlib import Path
import os
import subprocess
import tempfile
from unittest.mock import patch

from app import backups as module
from app.backup_storage import MARKER
from app.backups import Backups
from app.errors import AppError
from app.services import Store
from app.settings import Settings


def offline(call, *args):
    try:
        call(*args)
    except AppError as error:
        assert error.status == 503
    else:
        raise AssertionError('operation accepted on substitute storage')


def main():
    if os.stat('/proc/self/ns/mnt').st_ino == os.stat('/proc/1/ns/mnt').st_ino:
        raise SystemExit('run in a private mount namespace')
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        disk = root / 'disk'
        disk.mkdir()
        settings = Settings(root / 'data', 'fixture.cloudflareaccess.com', 'fixture')
        mount = settings.data_dir / 'backups'
        mount.mkdir(parents=True)
        mounted = False
        def attach():
            nonlocal mounted
            subprocess.run(['mount', '--bind', disk, mount], check=True)
            mounted = True

        def detach():
            nonlocal mounted
            subprocess.run(['umount', '-l', mount], check=True)
            mounted = False

        try:
            attach()
            with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
                source = root / 'fixture.yaml'
                source.write_bytes(b'fixture: private\n')
                ident = store.create(source, source.name, 'fixture')['id']
                encrypt = module.encrypt
                def unmount_before_encryption(*args):
                    detach()
                    return encrypt(*args)
                with patch.object(module, 'encrypt', unmount_before_encryption):
                    job = jobs.create('fixture-test-passphrase')['id']
                    jobs.pool.submit(lambda: None).result(timeout=15)
                row = jobs.get(job)
                assert row['status'] == 'failed' and row['size'] == 0
                work = disk / ('.work-' + job)
                assert (work / 'snapshot/private' / ident / 'versions/1.yaml').read_bytes() == source.read_bytes()
            with closing(Store(settings)) as store, closing(Backups(store)) as jobs:
                assert list(mount.iterdir()) == []
                offline(jobs.list)
                offline(jobs.create, 'fixture-test-passphrase')
                offline(jobs.delete, job)
                assert jobs.get(job) == row and list(mount.iterdir()) == []
                assert store.preview(ident) == source.read_bytes()
                attach()
                jobs.delete(job)
                assert not work.exists() and jobs.list()['items'] == []
                assert (disk / MARKER).is_file()
                detach()
                offline(jobs.create, 'fixture-test-passphrase')
                assert list(mount.iterdir()) == []
            print('Verified offline restart, plaintext cleanup and deletion on the original bind mount.')
        finally:
            if mounted:
                detach()


if __name__ == '__main__':
    main()
