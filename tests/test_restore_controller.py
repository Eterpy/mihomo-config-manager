import os
from pathlib import Path
import select
import signal
import subprocess

import pytest

from app import backup_cli
from app.backups import encrypt
from tests.test_backups import PASSWORD


@pytest.fixture
def controller(tmp_path):
    project = tmp_path / 'project'
    scripts = project / 'scripts'
    scripts.mkdir(parents=True)
    (project / 'state').mkdir()
    (project / 'published').mkdir()
    source = Path('scripts')
    (scripts / 'backup.sh').write_text((source / 'backup.sh').read_text().replace('[ -t 0 ]', 'true'))
    (scripts / 'check-compose-project.sh').write_bytes((source / 'check-compose-project.sh').read_bytes())
    (scripts / 'init-data.sh').write_text('exit 0\n')
    (project / '.env').write_text('BACKUP_MAX_MIB=2048\n')
    archive = tmp_path / 'sample.mcmbackup'
    archive.touch()
    tools = tmp_path / 'bin'
    tools.mkdir()
    for name, script in {
        'id': 'echo 0',
        'sync': 'exit 0',
        'flock': 'exit 0',
        'chown': 'exit 0',
        'docker': '''
printf '%s\\n' "$*" >> commands
case "$*" in
    "image inspect "*) [ ! -f missing-image ];;
    *Settings.from_env*) [ ! -f invalid-config ];;
    "compose up -d --wait public") [ ! -f fail-public ];;
    "compose up -d --wait admin") if [ -p wait-admin ]; then echo admin-start; read -r reply < wait-admin; fi;;
    "start -ai test-worker") [ ! -f detached-worker ];;
    "inspect --format {{.State.Status}}:{{.State.ExitCode}} test-worker") echo exited:0;;
    "compose down") [ ! -f fail-down ];;
    *"python -m app.restore_guard"*)
        case "$*" in *--clear-publication*) exit 0;; esac
        [ ! -f fail-guard ] || exit 1
        if [ -n "$GUARD_PYTHON" ]; then "$GUARD_PYTHON" -m app.restore_guard data published state .restore-work/expected-proof; fi;;
    "compose ps --all --quiet") if [ -f member ]; then echo other; fi;;
    "ps --no-trunc --quiet") if [ -f foreign ] && [ ! -f stopped ]; then echo other; fi;;
    "inspect --format "*) cat foreign;;
    *"app.backup_cli prepare"*) mkdir -p .restore-work/data/db; printf 'v3:%064d:%064d' 1 2 > .restore-work/data/.restore-proof; echo test-worker;;
    *"app.backup_cli verify"*) echo test-worker;;
    *) exit 0;;
esac''',
    }.items():
        path = tools / name
        path.write_text('#!/bin/sh\n' + script + '\n')
        path.chmod(0o700)
    env = dict(os.environ, PATH=str(tools) + ':' + os.environ['PATH'])
    env.pop('BACKUP_MAX_MIB', None)

    def command(action):
        return ['sh', str(scripts / 'backup.sh'), action, str(archive)]
    return project, env, command


@pytest.mark.parametrize('blocker', ['env', 'image', 'port', 'mount', 'app_config', 'stopped_member'])
def test_restore_conflict_before_decrypt_or_downtime(controller, blocker):
    project, env, command = controller
    if blocker == 'env':
        (project / '.env').unlink()
    elif blocker == 'app_config':
        (project / 'data').mkdir()
        (project / 'invalid-config').touch()
    elif blocker == 'stopped_member':
        (project / 'stopped').touch()
        (project / 'member').touch()
        (project / 'foreign').write_text(str(project.parent) + '\n')
    elif blocker == 'image':
        (project / 'missing-image').touch()
    else:
        (project / 'foreign').write_text('elsewhere\n' + ('18081' if blocker == 'port' else str(project / 'data/private')))
    result = subprocess.run(command('restore'), input='RESTORE\n', env=env, capture_output=True, text=True)
    assert result.returncode != 0
    audit = project / 'commands'
    calls = audit.read_text() if audit.exists() else ''
    assert 'compose down' not in calls and 'app.backup_cli' not in calls
    assert not (project / '.restore-work').exists()


@pytest.mark.parametrize('state,data_in_place,checked', [
    ('prepared', True, True),      # nothing stopped or moved yet: refuse before downtime
    ('prepared', False, False),    # data already moved before the journal advanced
    ('old_moved', False, False),
    ('installed', True, False),
    ('started', True, False),
])
def test_resume_checks_settings_only_before_services_stop(controller, state, data_in_place, checked):
    project, env, command = controller
    work = project / '.restore-work'
    work.mkdir()
    (work / 'old-dir').write_text('data.before-restore-20260101T000000Z\n')
    (project / '.restore-state').write_text(f'v2:{state}\n')
    if data_in_place:
        (project / 'data/db').mkdir(parents=True)
    (project / 'invalid-config').touch()
    result = subprocess.run(command('resume'), env=env, capture_output=True, text=True)
    calls = (project / 'commands').read_text()
    assert ('Settings.from_env' in calls) == checked
    assert '-v /data' not in calls
    if checked:
        assert result.returncode != 0 and '尚未停服' in result.stderr
        assert 'compose down' not in calls


@pytest.mark.parametrize('interrupt', [signal.SIGINT, signal.SIGQUIT, signal.SIGPIPE])
def test_controller_preconfirmation_signal_and_no_journal(controller, interrupt):
    project, env, command = controller
    with subprocess.Popen(command('restore'), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env, start_new_session=True) as proc:
        try:
            assert select.select([proc.stdout], [], [], 5)[0]
            assert b'RESTORE' in proc.stdout.readline()
            proc.send_signal(interrupt)
            assert proc.wait(timeout=5) != 0
        finally:
            if proc.poll() is None:
                proc.kill()
    assert not (project / '.restore-work').exists()
    assert not (project / '.restore-state').exists()
    assert 'compose down' not in (project / 'commands').read_text()
    result = subprocess.run(command('resume'), capture_output=True, text=True, env=env)
    assert result.returncode != 0 and '没有可续作' in result.stderr


def test_controller_resume_preserves_prior_old_directories(controller):
    project, env, command = controller
    (project / 'data/db').mkdir(parents=True)
    (project / 'data/previous').touch()
    for old in ['data.before-restore', 'data.before-restore-20260101T000000Z']:
        (project / old).mkdir()
        (project / old / 'keep').touch()
    (project / 'fail-down').touch()
    result = subprocess.run(command('restore'), input='RESTORE\n', env=env, capture_output=True, text=True)
    assert result.returncode != 0 and 'resume' in result.stderr
    assert (project / '.restore-state').read_text().strip() == 'v3:prepared'
    old_dir = (project / '.restore-work/old-dir').read_text().strip()
    assert '--max-mib 2048' in (project / 'commands').read_text()
    (project / 'fail-down').unlink()
    resumed = subprocess.run(command('resume'), env=env, check=True, capture_output=True, text=True)
    assert '恢复完成' in resumed.stdout and old_dir in resumed.stdout
    assert not resumed.stderr
    assert (project / old_dir / 'previous').is_file()
    assert (project / 'data.before-restore/keep').is_file()
    assert (project / 'data.before-restore-20260101T000000Z/keep').is_file()
    assert not (project / '.restore-work').exists() and not (project / '.restore-state').exists()


def test_success_report_and_verify_cleanup(controller):
    project, env, command = controller
    (project / 'data/db').mkdir(parents=True)
    verified = subprocess.run(command('verify'), env=env, capture_output=True)
    assert verified.returncode == 0 and not (project / '.restore-work').exists()
    restored = subprocess.run(command('restore'), input='RESTORE\n', env=env, check=True, capture_output=True, text=True)
    old_dir, = project.glob('data.before-restore-*')
    assert '恢复完成' in restored.stdout and old_dir.name in restored.stdout
    assert not restored.stderr


@pytest.mark.parametrize('setting', ['"2048"', '${ARCHIVE_LIMIT:-2048}'])
def test_resume_after_stop_needs_no_decryption_limit(controller, setting):
    project, env, command = controller
    (project / '.env').write_text(f'BACKUP_MAX_MIB={setting}\n')
    (project / 'fail-guard').touch()
    result = subprocess.run(command('restore'), input='RESTORE\n', env={**env, 'BACKUP_MAX_MIB': '4096'},
                            capture_output=True, text=True)
    assert result.returncode != 0 and 'resume' in result.stderr
    audit = project / 'commands'
    assert '--max-mib 4096' in audit.read_text() and 'compose down' in audit.read_text()
    assert (project / '.restore-state').read_text().strip() == 'v3:installed'
    (project / 'fail-guard').unlink()
    audit.write_text('')
    resumed = subprocess.run(command('resume'), env=env, check=True, capture_output=True, text=True)
    assert '恢复完成' in resumed.stdout
    assert 'app.backup_cli' not in audit.read_text() and 'compose up -d --wait public' in audit.read_text()


@pytest.mark.parametrize('line', ['BACKUP_MAX_MIB="2048"', "BACKUP_MAX_MIB='2048'",
                                  'BACKUP_MAX_MIB=2048 # comment', 'export BACKUP_MAX_MIB=2048',
                                  'BACKUP_MAX_MIB=2048\r', ' export BACKUP_MAX_MIB = "2048" # comment\r'])
def test_verify_accepts_compose_numeric_literals(controller, line):
    project, env, command = controller
    (project / '.env').write_bytes((line + '\n').encode())
    subprocess.run(command('verify'), env=env, check=True, capture_output=True)
    assert '--max-mib 2048\n' in (project / 'commands').read_text()


def test_missing_completion_marker_cannot_exit_successfully(controller):
    project, env, command = controller
    script = project / 'scripts/backup.sh'
    # Simulate a premature exit whose last command succeeded.
    script.write_text(script.read_text().replace('echo "恢复完成。', 'exit 0\necho "恢复完成。'))
    result = subprocess.run(command('restore'), input='RESTORE\n', env=env, text=True, capture_output=True)
    assert result.returncode != 0 and '恢复完成' not in result.stdout


@pytest.mark.parametrize('value', ['0', '102401', 'invalid', '2048#not-a-comment', '"2048 # inside quotes"'])
def test_invalid_restore_limit_stops_before_docker(controller, value):
    project, env, command = controller
    (project / '.env').write_text(f'BACKUP_MAX_MIB={value}\n')
    result = subprocess.run(command('verify'), env=env, capture_output=True, text=True)
    assert result.returncode != 0 and 'BACKUP_MAX_MIB 必须是 1–102400' in result.stderr
    assert not (project / 'commands').exists()


def test_compose_conflicts_compare_physical_directories(controller):
    project, env, _ = controller
    alias = project.parent / 'deployment alias'
    alias.symlink_to(project, target_is_directory=True)
    (project / 'data').mkdir()
    def check():
        return subprocess.run(['sh', 'scripts/check-compose-project.sh'], cwd=alias, env=env, capture_output=True)
    member = project / 'member'
    member.touch()
    details = project / 'foreign'
    details.write_text(str(alias) + '\n')
    assert check().returncode == 0
    details.write_text(str(project.parent) + '\n')
    assert check().returncode != 0
    details.write_text(str(project.parent / 'missing owner') + '\n')
    assert check().returncode != 0
    member.unlink()
    details.write_text('elsewhere\n' + str(alias / 'data') + '\n')
    assert check().returncode != 0
    db = project / 'data/db/manager.sqlite3'
    db.parent.mkdir()
    db.touch()
    file_alias = project.parent / 'database alias'
    file_alias.symlink_to(db)
    for mount in [alias / 'data/db/manager.sqlite3', file_alias]:
        details.write_text(f'elsewhere\n{mount}\n')
        assert check().returncode != 0
    details.write_text(f'elsewhere\n{project / ".env"}\n')
    assert check().returncode == 0


def test_unresolvable_mount_blocks_preflight(controller):
    project, env, _ = controller
    alias = project.parent / 'alias'
    alias.symlink_to(project)
    data = project / 'data'
    (data / 'db').mkdir(parents=True)
    (data / 'db/manager.sqlite3').touch()
    mount = alias / 'data/db/manager.sqlite3'
    (project / 'foreign').write_text(f'owner=/former/deployment\n{mount}\n')
    # Also exercise the lookup failure when the test runner can traverse mode 000 (root).
    realpath = project.parent / 'bin/realpath'
    realpath.write_text('#!/bin/sh\nexit 1\n')
    realpath.chmod(0o700)
    data.chmod(0)
    try:
        result = subprocess.run(['sh', 'scripts/check-compose-project.sh'], cwd=project, env=env,
                                capture_output=True, text=True)
        assert result.returncode != 0 and '无法核实容器路径' in result.stderr
    finally:
        data.chmod(0o700)


@pytest.mark.parametrize('fault,message', [('password', '密码错误'), ('tamper', '文件已被修改'),
                                           ('format', '文件头'), ('size', '超过 BACKUP_MAX_MIB')])
def test_cli_classifies_verification_failures(tmp_path, monkeypatch, capsys, fault, message):
    archive = tmp_path / 'example.mcmbackup'
    dest = tmp_path / 'out'
    if fault == 'size':
        with archive.open('wb') as stream:
            stream.truncate(18 * 1024**2)
    elif fault == 'format':
        archive.write_bytes(b'unknown')
    else:
        source = tmp_path / 'plain'
        source.write_bytes(b'fixture')
        encrypt(source, archive, PASSWORD, 1024**2)
        if fault == 'tamper':
            with archive.open('r+b') as stream:
                stream.seek(-1, 2)
                bit = stream.read(1)[0] ^ 1
                stream.seek(-1, 2)
                stream.write(bytes([bit]))
    monkeypatch.setattr(backup_cli.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(backup_cli.getpass, 'getpass', lambda _: 'other-test-password' if fault == 'password' else PASSWORD)
    monkeypatch.setattr(backup_cli.sys, 'argv', ['backup_cli', 'verify', str(archive), str(dest), '--max-mib', '1'])
    assert backup_cli.main() == 1
    output = capsys.readouterr().err
    assert message in output and PASSWORD not in output and not dest.exists()


@pytest.mark.parametrize('action', ['verify', 'prepare'])
def test_cli_preserves_destination_created_during_password_prompt(tmp_path, monkeypatch, capsys, action):
    archive = tmp_path / 'archive.mcmbackup'
    archive.touch()
    destination = tmp_path / 'output'
    def other_operation(_):
        destination.mkdir()
        (destination / 'keep').write_bytes(b'other operation')
        return PASSWORD
    monkeypatch.setattr(backup_cli.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(backup_cli.getpass, 'getpass', other_operation)
    monkeypatch.setattr(backup_cli.sys, 'argv', ['backup_cli', action, str(archive), str(destination)])
    assert backup_cli.main() == 1 and '目标目录已存在' in capsys.readouterr().err
    assert (destination / 'keep').read_bytes() == b'other operation'


@pytest.mark.parametrize('action', ['verify', 'prepare'])
def test_offline_cli_cleans_only_verification_result(tmp_path, application, client, upload, monkeypatch, action):
    from tests.test_backups import finish
    upload()
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, ident)['status'] == 'ready'
    archive = application.state.backups.root / (ident + '.mcmbackup')
    dest = tmp_path / 'result'
    monkeypatch.setattr(backup_cli.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(backup_cli.getpass, 'getpass', lambda _: PASSWORD)
    monkeypatch.setattr(backup_cli.sys, 'argv', ['backup_cli', action, str(archive), str(dest)])
    assert backup_cli.main() == 0
    if action == 'verify':
        assert not dest.exists()
    else:
        assert (dest / '.restore-proof').is_file() and (dest / 'db/manager.sqlite3').is_file()


def test_detached_worker_stopped_before_plaintext_cleanup(controller):
    project, env, command = controller
    (project / 'detached-worker').touch()
    result = subprocess.run(command('restore'), env=env, capture_output=True)
    assert result.returncode != 0
    calls = (project / 'commands').read_text()
    assert 'src=' + str(project / '.restore-work/archive.mcmbackup') + ',dst=/archive,readonly' in calls
    assert 'rm -f test-worker' in calls and 'compose down' not in calls
    assert not (project / '.restore-work').exists()


def test_cleanup_failure_reports_plaintext(controller):
    project, env, command = controller
    (project / 'detached-worker').touch()
    rm = project.parent / 'bin/rm'
    rm.write_text('#!/bin/sh\nexit 1\n')
    rm.chmod(0o700)
    result = subprocess.run(command('restore'), env=env, capture_output=True, text=True)
    assert result.returncode != 0 and '手动清理 .restore-work' in result.stderr
    assert 'rm -f test-worker' in (project / 'commands').read_text()


@pytest.mark.parametrize('journal,proof', [
    ('v3:', 'a' * 64),
    ('v2:', 'v3:' + 'b' * 64 + ':' + 'a' * 64),
    ('', 'x' * 64),
    ('v3:', None),
])
@pytest.mark.parametrize('phase', ['prepared', 'started'])
def test_mismatched_restore_proof_preserves_journal(controller, journal, proof, phase):
    project, env, command = controller
    work = project / '.restore-work'
    (work / 'data').mkdir(parents=True)
    (project / 'data').mkdir()
    (work / 'old-dir').write_text('data.before-restore-20260101T000000Z')
    if proof is not None:
        (work / 'expected-proof').write_text(proof)
        candidate = work / 'data' if phase == 'prepared' else project / 'data'
        (candidate / '.restore-proof').write_text(proof)
    state = project / '.restore-state'
    state.write_text(journal + phase)
    result = subprocess.run(command('resume'), env=env, capture_output=True, text=True)
    assert result.returncode != 0 and '安装标识不匹配' in result.stderr
    commands = (project / 'commands').read_text()
    assert 'compose down' not in commands and 'compose up' not in commands
    assert state.read_text() == journal + phase and (work / 'data').is_dir()


def test_resume_started_admin_preserves_new_changes(controller, settings):
    from dataclasses import replace
    from app.services import Store
    from app.restore_guard import token_fingerprint
    project, env, command = controller
    settings = replace(settings, data_dir=project / 'data', published_dir=None, state_dir=None)
    store = Store(settings)
    src = project / 'fixture.yaml'
    src.write_bytes(b'value: 1')
    item = store.create(src, 'sample.yaml', 'sample')
    with store.db.connect() as con:
        proof = token_fingerprint(con)
    store.close()
    work = project / '.restore-work'
    work.mkdir()
    (project / 'data/.restore-proof').write_text(proof)
    (work / 'expected-proof').write_text(proof)
    (work / 'old-dir').write_text('data.before-restore-20260101T000000Z')
    (project / '.restore-state').write_text('v2:installed')
    (project / 'fail-public').touch()
    # Run the real guard at the script's guard step; Docker lifecycle operations are stubbed.
    import sys
    env.update(GUARD_PYTHON=sys.executable, PYTHONPATH=str(Path.cwd()))
    from app.restore_guard import verify_install
    result = subprocess.run(command('resume'), env=env, text=True, capture_output=True)
    assert result.returncode != 0 and '管理端修改会保留' in result.stderr
    assert (project / '.restore-state').read_text().strip() == 'v2:started'
    store = Store(settings)
    store.change(item['id'], 'disable')
    store.close()
    with pytest.raises(ValueError):
        verify_install(settings.data_dir, work / 'expected-proof', settings.published_dir)
    (project / 'fail-public').unlink()
    (project / 'commands').write_text('')
    subprocess.run(command('resume'), env=env, check=True, capture_output=True)
    calls = (project / 'commands').read_text()
    assert 'compose down' not in calls and 'app.restore_guard' not in calls
    assert not (project / '.restore-state').exists() and not work.exists()
    store = Store(settings)
    try:
        assert not store.get(item['id'])['enabled']
    finally:
        store.close()

def test_resume_after_api_write_during_admin_start(controller, settings, keys, client, upload, application):
    """Interrupt the controller inside compose up, after a real restored admin accepts a write."""
    import shutil
    import sys
    import time
    from contextlib import closing
    from dataclasses import replace
    from urllib.parse import urlsplit
    from fastapi.testclient import TestClient
    from app.auth import AccessVerifier
    from app.main import create_app
    from app.services import Store
    from tests.helpers import link, revision
    from tests.test_backups import finish

    project, env, command = controller
    item = upload().json()
    old_url = link(client, item)
    control_bytes = b'# enabled control\r\nproxies: []\r\n'
    control = upload(content=control_bytes, filename='control.yaml').json()
    old_control_url = link(client, control)
    ident = client.post('/api/backups', json={'password': PASSWORD}).json()['id']
    assert finish(client, ident)['status'] == 'ready'
    work = project / '.restore-work'
    work.mkdir()
    archive = application.state.backups.root / (ident + '.mcmbackup')
    backup_cli.prepare(archive, project / 'data', PASSWORD, 1024**3)
    shutil.copyfile(project / 'data/.restore-proof', work / 'expected-proof')
    (work / 'old-dir').write_text('data.before-restore-20260101T000000Z')
    journal = project / '.restore-state'
    journal.write_text('v3:installed')
    os.mkfifo(project / 'wait-admin')
    env.update(GUARD_PYTHON=sys.executable, PYTHONPATH=str(Path.cwd()))
    restored = replace(settings, data_dir=project / 'data', published_dir=None, state_dir=None)
    async def fetch():
        return keys.jwks()
    api = create_app(restored, AccessVerifier(restored, fetcher=fetch))
    with subprocess.Popen(command('resume'), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        try:
            assert select.select([process.stdout], [], [], 5)[0]
            assert process.stdout.readline().strip() == b'admin-start'
            with TestClient(api, base_url=restored.origin,
                            headers={'Cf-Access-Jwt-Assertion': keys.token(restored), 'Origin': restored.origin}) as admin:
                admin.headers['X-CSRF-Token'] = admin.get('/api/csrf').json()['csrf_token']
                current = admin.get('/api/configs/' + item['id']).json()
                control_url = link(admin, control)
                assert old_control_url != control_url
                new_url = link(admin, current)
                base = '/api/configs/' + current['id']
                assert old_url != new_url
                assert admin.post(base + '/disable', params=revision(admin, base)).status_code == 200
                os.killpg(process.pid, signal.SIGTERM)
                assert process.wait(timeout=5) != 0
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
    assert journal.read_text().strip() == 'v3:started'
    (project / 'wait-admin').unlink()
    # A different installation must still be rejected at the writable boundary.
    marker = project / 'data/.restore-proof'
    marker.write_text('0' * 64)
    (project / 'commands').write_text('')
    wrong = subprocess.run(command('resume'), env=env, capture_output=True, text=True)
    assert wrong.returncode != 0 and '安装标识不匹配' in wrong.stderr
    assert 'compose up' not in (project / 'commands').read_text()
    shutil.copyfile(work / 'expected-proof', marker)
    subprocess.run(command('resume'), env=env, capture_output=True, check=True)
    calls = (project / 'commands').read_text()
    assert 'compose down' not in calls and 'app.restore_guard' not in calls and 'compose up -d --wait public' in calls
    assert not journal.exists()
    with closing(Store(restored)) as store:
        assert not store.get(item['id'])['enabled']
        assert store.get(control['id'])['enabled']
        control_token = urlsplit(control_url).path.split('/')[2]
        assert (store.published / (control_token + '.yaml')).read_bytes() == control_bytes
        for url in (new_url, old_url, old_control_url):
            token = urlsplit(url).path.split('/')[2]
            assert not (store.published / (token + '.yaml')).exists()

    if os.getenv('NGINX_BIN'):
        import httpx
        (project / 'logs').mkdir()
        (project / 'nginx-tmp').mkdir()
        from tests.run_native import write_nginx_config
        config = write_nginx_config(project, restored.published_dir, project / 'nginx-tmp')
        nginx = subprocess.Popen([os.environ['NGINX_BIN'], '-p', str(project), '-c', str(config), '-g', 'daemon off;'])
        try:
            with httpx.Client(trust_env=False, timeout=2) as http:
                for _ in range(100):
                    try:
                        if http.get('http://127.0.0.1:18093/healthz').status_code == 204:
                            break
                    except httpx.ConnectError:
                        pass
                    assert nginx.poll() is None
                    time.sleep(.05)
                for method in ('GET', 'HEAD'):
                    for url in (old_url, new_url, old_control_url):
                        assert http.request(method, 'http://127.0.0.1:18092' + urlsplit(url).path).status_code == 404
                    positive = http.request(method, 'http://127.0.0.1:18092' + urlsplit(control_url).path)
                    assert positive.status_code == 200
                    assert positive.content == (control_bytes if method == 'GET' else b'')
                    assert int(positive.headers['content-length']) == len(control_bytes)
        finally:
            nginx.terminate()
            nginx.wait(timeout=5)
