"""The SecretStore ships as a stub; the repo path must surface that cleanly."""

import pytest

from app.core.ingestion.service import ingest_resource
from app.core.secret_store import SecretStore
from app.models import Resource
from tests.conftest import FakeLlm


@pytest.fixture(autouse=True)
def key_path(monkeypatch, tmp_path):
    from app.config import get_settings

    monkeypatch.setenv("CREDENTIAL_KEY_PATH", str(tmp_path / "key"))
    get_settings.cache_clear()
    yield tmp_path / "key"
    get_settings.cache_clear()


def test_secret_store_encrypts_and_replaces_token(db, key_path):
    from app.models import Credential
    from sqlalchemy import select

    store = SecretStore(db)
    store.save("gitlab-pat", "glpat-first-secret")
    row = db.scalar(select(Credential))
    assert b"glpat-first-secret" not in row.encrypted_value
    assert b"glpat-first-secret" not in key_path.read_bytes()
    assert SecretStore(db).get("gitlab-pat") == "glpat-first-secret"
    store.save("gitlab-pat", "glpat-replacement")
    assert store.get("gitlab-pat") == "glpat-replacement"
    assert len(db.scalars(select(Credential)).all()) == 1
    assert b"glpat-replacement" not in row.encrypted_value


def test_private_repo_ingestion_reports_missing_token(db):
    resource = Resource(
        kind="repo",
        locator="https://git.doit.wisc.edu/example/team-repo.git",
        credential_ref="gitlab-pat",
        ingest_status="pending",
    )
    db.add(resource)
    db.commit()
    result = ingest_resource(db, FakeLlm({}), resource.id)
    assert result.ingest_status == "error"
    assert "Resources page" in result.ingest_error
    assert "re-ingest" in result.ingest_error


def test_public_repo_clones_anonymously_without_secret_store(db, monkeypatch, tmp_path):
    """A repo with no credential_ref never touches SecretStore (whose stub
    would raise) and clones with the plain URL — public repos work in the
    starter."""
    from app.core.ingestion import repo_fetch

    commands = []

    class FakeCompleted:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return FakeCompleted()

    monkeypatch.setattr(repo_fetch.subprocess, "run", fake_run)
    monkeypatch.setenv("REPO_CLONE_DIR", str(tmp_path))
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        dest = repo_fetch.clone_or_pull(
            db, "https://gitlab.com/example/public-repo.git", None
        )
        assert commands[0][:2] == ["git", "clone"]
        assert commands[0][2] == "https://gitlab.com/example/public-repo.git"
        assert "oauth2" not in commands[0][2]
        assert str(dest).startswith(str(tmp_path))
    finally:
        get_settings.cache_clear()


def test_private_clone_never_puts_the_token_in_the_url_or_argv(
    db, monkeypatch, tmp_path
):
    """Git saves the clone URL in .git/config, so a token in the URL would
    sit on disk in plaintext. The token travels as a header via env only."""
    from app.core.ingestion import repo_fetch

    seen = []

    class FakeCompleted:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen.append((cmd, kwargs.get("env") or {}))
        return FakeCompleted()

    class StubStore:
        def __init__(self, db):
            pass

        def get(self, ref):
            return "glpat-SECRET-123"

    monkeypatch.setattr(repo_fetch.subprocess, "run", fake_run)
    monkeypatch.setattr(repo_fetch, "SecretStore", StubStore)
    monkeypatch.setenv("REPO_CLONE_DIR", str(tmp_path))
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        repo_fetch.clone_or_pull(
            db, "https://git.example.edu/team/private.git", "gitlab-pat"
        )
        cmd, env = seen[0]
        assert "glpat-SECRET-123" not in " ".join(cmd)
        assert cmd[2] == "https://git.example.edu/team/private.git"
        assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
        assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "url",
    [
        "http://git.doit.wisc.edu/team/repo.git",
        "https://user@git.doit.wisc.edu/team/repo.git",
        "https://oauth2:secret@git.doit.wisc.edu/team/repo.git",
        "https://git.doit.wisc.edu:8443/team/repo.git",
    ],
)
def test_private_repo_rejects_unsafe_destinations(db, url):
    from app.core.ingestion.repo_fetch import clone_or_pull

    with pytest.raises(ValueError, match="HTTPS"):
        clone_or_pull(db, url, "gitlab-pat")


def test_optional_host_allowlist_is_enforced_when_set(db, monkeypatch):
    from app.config import get_settings
    from app.core.ingestion.repo_fetch import clone_or_pull

    monkeypatch.setenv("GITLAB_ALLOWED_HOSTS", "git.doit.wisc.edu, gitlab.com")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="allowed GitLab host"):
            clone_or_pull(db, "https://evil.example/team/repo.git", "gitlab-pat")
    finally:
        get_settings.cache_clear()


def test_same_path_on_different_hosts_uses_different_clones():
    from app.core.ingestion.repo_fetch import local_clone_path

    assert local_clone_path("https://gitlab.com/team/repo.git") != local_clone_path(
        "https://git.doit.wisc.edu/team/repo.git"
    )


def test_existing_private_clone_pulls_explicit_validated_url(db, monkeypatch, tmp_path):
    from app.core.ingestion import repo_fetch
    from app.config import get_settings

    monkeypatch.setenv("REPO_CLONE_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        url = "https://git.doit.wisc.edu/team/repo.git"
        (repo_fetch.local_clone_path(url) / ".git").mkdir(parents=True)
        SecretStore(db).save("gitlab-pat", "example-token")
        calls = []

        class Result:
            returncode = 0
            stdout = ""

        def run(command, **kwargs):
            calls.append((command, kwargs))
            result = Result()
            if "--show-current" in command:
                result.stdout = "main\n"
            if "--get" in command:
                result.stdout = "refs/heads/main\n"
            return result

        monkeypatch.setattr(repo_fetch.subprocess, "run", run)
        repo_fetch.clone_or_pull(db, url, "gitlab-pat")
        assert calls[-1][0][-2:] == [url, "refs/heads/main"]
        assert calls[-1][1]["env"]["GIT_CONFIG_VALUE_1"] == "false"
    finally:
        get_settings.cache_clear()


def test_real_clone_pull_keeps_tracked_branch(db, monkeypatch, tmp_path):
    import subprocess
    from app.config import get_settings
    from app.core.ingestion.repo_fetch import clone_or_pull

    def git(*args):
        return subprocess.run(
            ["git", *map(str, args)], check=True, capture_output=True, text=True
        )

    source = tmp_path / "source"
    git("init", "-b", "main", source)
    git("-C", source, "config", "user.email", "test@example.invalid")
    git("-C", source, "config", "user.name", "Test")
    (source / "notes.txt").write_text("first")
    git("-C", source, "add", "notes.txt")
    git("-C", source, "commit", "-m", "initial")
    monkeypatch.setenv("REPO_CLONE_DIR", str(tmp_path / "clones"))
    get_settings.cache_clear()
    try:
        clone = clone_or_pull(db, str(source), None)
        (source / "notes.txt").write_text("updated main")
        git("-C", source, "commit", "-am", "update main")
        git("-C", source, "checkout", "-b", "other")
        (source / "notes.txt").write_text("other branch")
        git("-C", source, "commit", "-am", "other branch")
        clone_or_pull(db, str(source), None)
        assert (clone / "notes.txt").read_text() == "updated main"
    finally:
        get_settings.cache_clear()
