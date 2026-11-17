"""GitLab repo fetching — public repos work as-is; private repos use SecretStore.

A repo resource with no `credential_ref` is treated as public and cloned
anonymously — that works in the starter today. A private repo (the course's
lecture and team-project repos) carries a `credential_ref`, and that path is
authenticated using the PAT from `SecretStore`. The rest of the pipeline (walking
files, per-file classification) is shared by both paths.

SECURITY: the token never goes in the clone URL. Git saves the remote URL
in the clone's .git/config, so a token there would sit on disk in plaintext.
It is passed to each git process as an HTTP header through environment
config instead (not argv, so it doesn't show in a process listing). Never
persist, print, or log the token.
"""

import base64
import hashlib
import os
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.config import get_settings
from app.core.secret_store import SecretStore

# Files worth extracting text from when walking a repo.
DOC_SUFFIXES = {".md", ".txt", ".markdown", ".rst", ".pdf"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", "dist", ".venv", "venv"}


def _git_env(token: str | None) -> dict[str, str]:
    """Environment for a git process, carrying the PAT as an auth header.

    GitLab accepts HTTP Basic auth with user `oauth2` and the PAT as the
    password. GIT_CONFIG_* applies the header to this one process only;
    nothing is written to the clone's .git/config.
    """
    env = dict(os.environ)
    if token:
        basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
        env.update(
            {
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
                "GIT_CONFIG_KEY_1": "http.followRedirects",
                "GIT_CONFIG_VALUE_1": "false",
            }
        )
    return env


def local_clone_path(repo_url: str) -> Path:
    """Where clone_or_pull() keeps the local clone of `repo_url`."""
    return Path(get_settings().repo_clone_dir) / _slug(repo_url)


def _check_private_repo_url(repo_url: str) -> None:
    """Refuse a URL the token must not be sent to.

    Always: HTTPS (never a plaintext header), no user/password embedded in
    the URL (git would save it in .git/config), and the default port. The
    host allowlist is opt-in via GITLAB_ALLOWED_HOSTS; empty allows any host.
    Redirects are disabled separately in _git_env so the header can't follow
    one off-host.
    """
    parsed = urlparse(repo_url)
    try:
        valid_port = parsed.port in (None, 443)
    except ValueError:
        valid_port = False
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or not valid_port
    ):
        raise ValueError(
            "Private repository URL must use HTTPS on the default port, "
            "without credentials in the URL."
        )
    allowed = {
        host.strip().lower()
        for host in get_settings().gitlab_allowed_hosts.split(",")
        if host.strip()
    }
    if allowed and parsed.hostname.lower() not in allowed:
        raise ValueError(
            f"Private repository host {parsed.hostname!r} is not an allowed GitLab "
            "host (GITLAB_ALLOWED_HOSTS)."
        )


def clone_or_pull(db: Session, repo_url: str, credential_ref: str | None) -> Path:
    """Clone the repo (or pull if already cloned); returns the local path.

    `credential_ref=None` means a public repo — cloned anonymously, no
    SecretStore involved. A missing private-repo credential raises an
    actionable error before git is run.
    """
    if credential_ref:
        _check_private_repo_url(repo_url)
    token = SecretStore(db).get(credential_ref) if credential_ref else None
    dest = local_clone_path(repo_url)
    if (dest / ".git").exists():
        branch = subprocess.run(
            ["git", "-C", str(dest), "branch", "--show-current"],
            capture_output=True,
            text=True,
        )
        if branch.returncode != 0 or not branch.stdout.strip():
            raise RuntimeError("Cannot update repository: no branch is checked out.")
        tracking = subprocess.run(
            [
                "git",
                "-C",
                str(dest),
                "config",
                "--get",
                f"branch.{branch.stdout.strip()}.merge",
            ],
            capture_output=True,
            text=True,
        )
        ref = tracking.stdout.strip()
        if tracking.returncode != 0 or not ref.startswith("refs/heads/"):
            raise RuntimeError(
                "Cannot update repository: the current branch has no tracked branch."
            )
        command = ["git", "-C", str(dest), "pull", "--ff-only", repo_url, ref]
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        command = ["git", "clone", repo_url, str(dest)]
    result = subprocess.run(
        command, capture_output=True, text=True, env=_git_env(token)
    )
    if result.returncode != 0:
        # stderr may echo the remote URL — scrub before surfacing.
        message = result.stderr.replace(token, "***") if token else result.stderr
        raise RuntimeError(f"git failed for {repo_url}: {message}")
    return dest


def refresh_resource_repo(bound_llm, resource_id: int) -> Path:
    """Refresh an ingested repo using its configured credential reference.

    The harness supplies the bound session; agents do not query storage or
    handle credential material themselves.
    """
    from app.models import Resource

    resource = bound_llm.db.get(Resource, resource_id)
    if resource is None or resource.kind != "repo":
        raise ValueError(
            "Project repository is no longer available. Re-ingest it on the Resources page."
        )
    return clone_or_pull(bound_llm.db, resource.locator, resource.credential_ref)


def _slug(repo_url: str) -> str:
    path = urlparse(repo_url).path.strip("/").replace("/", "__").removesuffix(".git")
    digest = hashlib.sha256(repo_url.encode("utf-8")).hexdigest()[:16]
    return f"{path[:120]}-{digest}"


def walk_repo(repo_path: Path) -> list[dict]:
    """List the repo's taggable sub-items.

    Doc-like files get their text extracted for LLM classification; other
    files are listed with empty content and can be classified
    deterministically (in a project repo they default to `project-code`).
    """
    from app.core.ingestion.extract import MAX_CONTENT_CHARS, extract_file

    items: list[dict] = []
    for path in sorted(repo_path.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        rel = str(path.relative_to(repo_path))
        entry = {"path": rel, "title": path.name, "content": ""}
        if path.suffix.lower() in DOC_SUFFIXES:
            try:
                entry["content"] = extract_file(str(path))[:MAX_CONTENT_CHARS]
            except Exception:
                pass
        items.append(entry)
    return items


def repo_git_evidence(repo_path: Path) -> dict:
    """Structured git metadata for `project-code` items (the evidence
    source_refs carry instead of a prose excerpt)."""

    def _git(*args: str) -> str:
        out = subprocess.run(
            ["git", "-C", str(repo_path), *args], capture_output=True, text=True
        )
        return out.stdout.strip()

    return {
        "head_sha": _git("rev-parse", "HEAD"),
        "head_date": _git("log", "-1", "--format=%cI"),
        "commit_count": _git("rev-list", "--count", "HEAD"),
        "recent_commits": _git("log", "-5", "--format=%h %cI %s").splitlines(),
    }
