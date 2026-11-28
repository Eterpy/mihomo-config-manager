import shutil
import pytest
import asyncio
import jwt
import os
import subprocess
from pathlib import Path

from app.auth import AccessVerifier
from app.errors import AppError
from app.services import Store
from app.validation import validate_yaml


@pytest.mark.parametrize("tag", ["int", "float"])
def test_scalar_conversion_error_never_echoes_secrets(upload, tag, caplog, application):
    secret = "sensitive-node-password-fixture"
    response = upload(f"password: !!{tag} '{secret}'\n".encode())
    assert response.status_code == 422
    assert secret not in response.text
    assert secret not in caplog.text
    store = application.state.store
    assert store.list() == []
    assert not list(store.published.iterdir())
    assert not list(store.incoming.iterdir())


@pytest.mark.parametrize("path", ["/", "/api/configs", "/api/status", "/openapi.json", "/static/app.js", "/static/../settings.py"])
@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_no_unauthenticated_admin_route(client, path, method):
    response = client.request(method, path, headers={"Cf-Access-Jwt-Assertion": "", "Cf-Access-Authenticated-User-Email": "owner@example.invalid"})
    assert response.status_code == 401


@pytest.mark.parametrize("claim", ["exp", "iat", "iss", "aud", "sub"])
def test_missing_signed_claim_denied(settings, keys, claim):
    claims = jwt.decode(keys.token(settings), options={"verify_signature": False})
    del claims[claim]
    token = jwt.encode(claims, keys.private, algorithm="RS256", headers={"kid": keys.kid, "jku": "https://attacker.invalid/keys", "jwk": keys.jwks()["keys"][0]})
    async def fetch_configured_keys():
        return keys.jwks()
    async def check():
        verifier = AccessVerifier(settings, fetcher=fetch_configured_keys)
        with pytest.raises(AppError) as exc:
            await verifier.verify(token)
        assert exc.value.status == 401
    asyncio.run(check())


def test_yaml_python_tag_cannot_execute(settings, tmp_path):
    marker = tmp_path / "must-not-exist"
    path = tmp_path / "unsafe.yaml"
    path.write_text(f"value: !!python/object/apply:os.system ['touch {marker}']")
    with pytest.raises(AppError):
        validate_yaml(path, settings)
    assert not marker.exists()


def test_successful_revocations_survive_restart(settings, tmp_path):
    source = tmp_path / "profile.yaml"
    source.write_bytes(b"proxies: []\n")
    store = Store(settings)
    disabled = store.create(source, "disabled.yaml", "disabled")
    deleted = store.create(source, "deleted.yaml", "deleted")
    rotated = store.create(source, "rotated.yaml", "rotated")
    old_links = [store.subscription_url(row["id"]) for row in (disabled, deleted, rotated)]
    store.change(disabled["id"], "disable")
    store.change(deleted["id"], "delete")
    new = store.change(rotated["id"], "rotate-token")
    store.close()
    recovered = Store(settings)
    try:
        for old in old_links:
            assert not (recovered.published / (old.split("/")[-2] + ".yaml")).exists()
        assert (recovered.published / (recovered.subscription_url(new["id"]).split("/")[-2] + ".yaml")).read_bytes() == source.read_bytes()
        assert (recovered.private.stat().st_mode & 0o777) == 0o700
        assert (recovered.root.stat().st_mode & 0o777) == 0o700
    finally:
        recovered.close()


@pytest.mark.parametrize("version,missing,ss_result,error", [
    ("27.5.1", None, "free", "需要 Docker Engine"),
    ("28.0.0", None, "free", None),
    ("29.1.0", None, "free", None),
    ("unknown", None, "free", "无法确认"),
    ("29.1.0", "data/db", "free", "缺少 data/db"),
    ("29.1.0", "data/private", "free", "缺少 data/private"),
    ("29.1.0", "published", "free", "缺少 published"),
    ("29.1.0", None, "busy", "已被占用"),
    ("29.1.0", None, "missing", "缺少 ss"),
    ("29.1.0", None, "failed", "查询失败"),
])
def test_preflight_requires_safe_loopback_engine(tmp_path, version, missing, ss_result, error):
    original = Path(__file__).resolve().parents[1] / "scripts/preflight.sh"
    if not original.exists():
        pytest.skip("host deployment preflight tested outside container image")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "preflight.sh"
    script.write_bytes(original.read_bytes())
    (scripts / "check-compose-project.sh").write_bytes(original.with_name("check-compose-project.sh").read_bytes())
    (tmp_path / ".env").touch()
    (tmp_path / "data").mkdir()
    for directory in ("data/db", "data/private", "published", "state"):
        if directory != missing:
            (tmp_path / directory).mkdir(parents=True)
    commands = tmp_path / "bin"
    commands.mkdir()
    docker = commands / "docker"
    docker.write_text('#!/bin/sh\ncase "$1" in version) echo "$TEST_ENGINE_VERSION";; esac\n')
    docker.chmod(0o755)
    ss = commands / "ss"
    if ss_result != 'missing':
        ss.write_text("#!/bin/sh\n" + {'free': 'exit 0', 'busy': 'echo LISTEN', 'failed': 'exit 2'}[ss_result])
        ss.chmod(0o755)
    # Keep a host installation of ss out of the command search path.
    for utility in ('sh', 'dirname'):
        (commands / utility).symlink_to(shutil.which(utility))
    result = subprocess.run(["sh", str(script)], env=dict(os.environ, PATH=str(commands), TEST_ENGINE_VERSION=version), capture_output=True)
    assert (result.returncode == 0) == (error is None)
    if error:
        assert error in result.stderr.decode()
