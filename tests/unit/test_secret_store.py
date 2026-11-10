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
