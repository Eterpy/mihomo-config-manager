"""Run on a disposable Linux Docker host with the release admin image already built."""
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import urlopen
import uuid


def restore(project, archive):
    # util-linux script supplies a controlling terminal to the controller and docker attach.
    cmd = ['script', '-qefc', shlex.join(['sh', 'scripts/backup.sh', 'restore', str(archive)]), '/dev/null']
    with subprocess.Popen(cmd, cwd=project, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as proc:
        buffer = b''
        deadline = time.monotonic() + 180
        prompts = [('备份密码', b'fixture-password-for-restore'), ('输入 RESTORE', b'RESTORE')]
        try:
            for prompt, answer in prompts:
                while prompt.encode() not in buffer:
                    if not select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                        raise TimeoutError(f'等待提示超时：{prompt}')
                    block = os.read(proc.stdout.fileno(), 4096)
                    if not block:
                        raise RuntimeError(f'恢复在提示之前退出：{prompt}')
                    buffer += block
                buffer = b''
                proc.stdin.write(answer + b'\n')
                proc.stdin.flush()
            output, _ = proc.communicate(timeout=max(1, deadline - time.monotonic()))
            if proc.returncode or '恢复完成'.encode() not in output:
                raise RuntimeError('交互恢复未完成')
        finally:
            if proc.poll() is None:
                proc.kill()


def status(token_url):
    try:
        with urlopen('http://127.0.0.1:18080' + urlsplit(token_url).path, timeout=5) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, b''


def main():
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix='mcm-linux-restore-') as temporary:
        project = Path(temporary)
        for name in ['compose.yaml', 'nginx/nginx.conf', 'scripts/backup.sh',
                     'scripts/init-data.sh', 'scripts/check-compose-project.sh']:
            (project / name).parent.mkdir(exist_ok=True)
            shutil.copy(root / name, project / name)
        (project / '.env').write_text(
            f'COMPOSE_PROJECT_NAME=mcm-restore-{uuid.uuid4().hex}\nCF_ACCESS_TEAM_DOMAIN=test.cloudflareaccess.com\n'
            'CF_ACCESS_AUD=test-audience\nADMIN_HOSTNAME=admin.fixture.invalid\nPUBLIC_BASE_URL=https://cfg.fixture.invalid\n')

        def compose(*args, capture=False):
            return subprocess.run(['docker', 'compose', *args], cwd=project, check=True,
                                  stdout=subprocess.PIPE if capture else None, text=True).stdout

        try:
            subprocess.run(['sh', 'scripts/init-data.sh'], cwd=project, check=True)
            fixture = """
import json
from pathlib import Path
from app.backups import Backups
from app.services import Store
from app.settings import Settings
store = Store(Settings.from_env())
source = Path('/tmp/fixture.yaml')
source.write_bytes(b'fixture: history')
item = store.create(source, source.name, 'fixture')
source.write_bytes(b'proxies: []')
store.replace(item['id'], source, source.name)
with store.db.connect() as con:
    con.execute('ANALYZE')
backups = Backups(store)
job = backups.create('fixture-password-for-restore')
backups.close()
assert backups.get(job['id'])['status'] == 'ready'
print(json.dumps([job['id'], store.subscription_url(item['id'])]))
store.close()
"""
            output = compose('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python', 'admin', '-c', fixture, capture=True)
            ident, old = json.loads(output)
            compose('up', '-d', '--no-build', '--wait')
            assert status(old) == (200, b'proxies: []')
            pending = project / 'published' / ('.pending-' + uuid.uuid4().hex)
            pending.write_bytes(b'partial publication')
            restore(project, project / 'data/backups' / (ident + '.mcmbackup'))
            assert not pending.exists()
            assert status(old)[0] == 404
            check = """
import json,sqlite3
from app.restore_guard import token_fingerprint
from app.witness import read_json
from pathlib import Path
with sqlite3.connect('file:/data/db/manager.sqlite3?mode=ro',uri=True) as con:
    assert read_json(Path('/state/token-witness.json')) == dict(format=1,committed=token_fingerprint(con),pending=None)
    ident, token = con.execute('SELECT id,token FROM configs').fetchone()
    versions = Path('/data/private') / ident / 'versions'
    assert (versions / '1.yaml').read_bytes() == b'fixture: history'
    assert (versions / '2.yaml').read_bytes() == b'proxies: []'
print(json.dumps('/s/' + token + '/profile.yaml'))
"""
            new = json.loads(compose('exec', '-T', 'admin', 'python', '-c', check, capture=True))
            assert status(new) == (200, b'proxies: []')
            print('Linux Docker 交互恢复完成，旧链接 404、新链接 200、见证匹配。')
        finally:
            compose('down', '--remove-orphans')


if __name__ == '__main__':
    main()
