import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_compose_isolation():
    path = ROOT / "compose.yaml"
    if not path.exists():
        pytest.skip("deployment manifests are checked on host")
    services = yaml.safe_load(path.read_text())["services"]
    assert services["admin"]["ports"] == ["127.0.0.1:18081:8000"]
    assert services["public"]["ports"] == ["127.0.0.1:18080:8080"]
    mounts = {v["target"]: v for v in services["admin"]["volumes"]}
    for name in ["data", "published", "state"]:
        mount = mounts["/" + name]
        assert mount["source"] == "./" + name and not mount["bind"]["create_host_path"]
    public = services["public"]
    assert next(v["source"] for v in public["volumes"] if v["target"] == "/published") == "./published"
    assert "@sha256:" in public["image"]
    assert {v["target"] for v in public["volumes"]} == {"/published", "/etc/nginx/nginx.conf"}
    assert all(v["read_only"] for v in public["volumes"])
    for item in services.values():
        assert item["read_only"] and item["cap_drop"] == ["ALL"]
        assert item["user"].split(":")[0] != "0"
    test_services = yaml.safe_load((ROOT / "compose.test.yaml").read_text())["services"]
    for item in test_services.values():
        assert not item.get("ports")
        assert not item.get("env_file")
        for entry in item.get("tmpfs", []):
            assert entry.startswith("/tmp:") and "mode=" in entry


def test_build_context_excludes_profiles_and_secrets():
    path = ROOT / ".dockerignore"
    if not path.exists():
        pytest.skip("build context rules are checked on host")
    rules = [line for line in path.read_text().splitlines() if line and not line.startswith("#")]
    from scripts.package_release import source_files
    copy_sources = set()
    copied = set()
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        if line.startswith("COPY "):
            for pattern in line.split()[1:-1]:
                copy_sources.add("!" + pattern)
                matches = list(ROOT.glob(pattern))
                assert matches and all(path.is_file() for path in matches)
                copied.update(matches)
    allowed = set(source_files(ROOT))
    expected = {path for path in allowed if path.relative_to(ROOT).parts[0] in {"app", "tests", "scripts"}}
    assert copied == expected | {ROOT / name for name in ("requirements.txt", "requirements-dev.txt", "pyproject.toml")}
    assert rules[0] == "**"
    assert set(rules[1:]) == copy_sources | {"!Dockerfile"}


def test_frontend_uses_text_nodes():
    js = (ROOT / "app/static/app.js").read_text()
    assert "innerHTML" not in js and "eval(" not in js
    assert '$("#preview-content").textContent' in js


@pytest.mark.parametrize('shell', ['sh', 'dash'])
def test_upgrade_precheck_preserves_evidence_before_initialization(tmp_path, shell):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    script = scripts / 'init-data.sh'
    shutil.copy(ROOT / 'scripts/init-data.sh', script)
    tools = tmp_path / 'bin'
    tools.mkdir()
    for name, body in [('id', 'echo 0'), ('chown', 'exit 0')]:
        command = tools / name
        command.write_text('#!/bin/sh\n' + body + '\n')
        command.chmod(0o700)
    env = dict(os.environ, PATH=str(tools) + ':' + os.environ['PATH'])
    def run(*args):
        return subprocess.run([shell, str(script), *args], env=env, capture_output=True, text=True)

    record = tmp_path / 'data/quarantine/20261129T010203Z-a1b2_c3d'
    record.mkdir(parents=True)
    private = tmp_path / 'data/private'
    private.mkdir(mode=0o750)
    private.chmod(0o750)
    target = tmp_path / 'fixture-secret-target'
    target.write_bytes(b'evidence')
    link = record / 'sensitive-filename'
    link.symlink_to(target)
    def metadata():
        return [(s.st_mode, s.st_uid, s.st_gid, s.st_mtime_ns)
                for s in (p.lstat() for p in (record, private, target, link))]

    before = metadata()
    refused = run('--check')
    assert refused.returncode and record.name in refused.stderr and '受保护位置' in refused.stderr
    assert link.name not in refused.stderr and target.name not in refused.stderr
    assert metadata() == before and target.read_bytes() == b'evidence'
    assert not (tmp_path / 'published').exists() and not (tmp_path / 'state').exists()

    record.rename(tmp_path / 'saved-evidence')
    reserved = tmp_path / 'data/backups/lost+found'
    reserved.mkdir(parents=True, mode=0o700)
    (reserved / 'recovered-link').symlink_to(target)
    assert run('--check').returncode == 0
    assert not (tmp_path / 'data/db').exists() and not (tmp_path / 'published').exists()
    # A new link introduced after the live check must block initialization as well.
    active = private / 'sensitive-filename'
    active.symlink_to(target)
    refused = run()
    assert refused.returncode and '私有配置' in refused.stderr and active.name not in refused.stderr
    assert not (tmp_path / 'state').exists() and target.read_bytes() == b'evidence'
    active.unlink()
    assert run().returncode == 0
    assert (tmp_path / 'state').is_dir() and (tmp_path / 'published').is_dir()
    assert (tmp_path / 'saved-evidence' / link.name).is_symlink()
    assert (reserved / 'recovered-link').is_symlink()
    assert target.read_bytes() == b'evidence'

    find = tools / 'find'
    find.write_text('#!/bin/sh\necho sensitive-filename >&2\nexit 1\n')
    find.chmod(0o700)
    for args in [('--check',), ()]:
        refused = run(*args)
        assert refused.returncode and '遍历权限' in refused.stderr and 'sensitive-filename' not in refused.stderr
