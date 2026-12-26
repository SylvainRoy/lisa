"""Git operations on the markdown and ontology repositories."""

import logging
import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lisa.common.config import Config, config_dir

logger = logging.getLogger(__name__)

NETWORK_TIMEOUT = 120
FALLBACK_IDENTITY = ("Lisa", "lisa@localhost")
SSH_KEY_FILE = "id_ed25519"
TOKEN_ENV = "LISA_GIT_TOKEN"
# The token is read from the environment so it never appears in argv or .git/config.
TOKEN_HELPER = f'!f() {{ echo username=x-access-token; echo "password=${TOKEN_ENV}"; }}; f'


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class Change:
    status: str  # "A" added, "M" modified, "D" deleted, "R" renamed
    path: str
    old_path: str | None = None


@dataclass(frozen=True)
class GitAuth:
    github_token: str = ""
    ssh_key: Path | None = None


def auth_from_config(config: Config) -> GitAuth:
    key = config_dir() / SSH_KEY_FILE
    return GitAuth(config.security.github_token, key if key.is_file() else None)


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    message: str


def _run(
    repo: Path,
    *args: str,
    timeout: float | None = None,
    check: bool = True,
    auth: GitAuth | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"}
    options: list[str] = []
    if auth and auth.github_token:
        env[TOKEN_ENV] = auth.github_token
        key = "credential.https://github.com.helper"
        options = ["-c", f"{key}=", "-c", f"{key}={TOKEN_HELPER}"]
    if auth and auth.ssh_key:
        known_hosts = auth.ssh_key.with_name("known_hosts")
        env["GIT_SSH_COMMAND"] = shlex.join(
            [
                "ssh",
                "-i",
                str(auth.ssh_key),
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                f"UserKnownHostsFile={known_hosts}",
            ]
        )
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *options, *args],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            env=env,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[0]} failed: {exc}") from exc
    if check and result.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def ensure_repo(repo: Path) -> None:
    """Require `repo` to be the root of a work tree, not merely inside an enclosing one."""
    if not repo.is_dir():
        raise GitError(f"{repo} does not exist")
    top = _run(repo, "rev-parse", "--show-toplevel").stdout.rstrip("\n")
    if Path(top).resolve() != repo.resolve():
        raise GitError(f"{repo} is not a git repository")


def head_commit(repo: Path) -> str | None:
    """Return HEAD's hash, or None if the repository has no commit yet."""
    ensure_repo(repo)
    result = _run(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    return result.stdout.strip() or None


def repo_status(repo: Path) -> dict[str, Any]:
    """Branch, last commit, local changes and distance to the upstream as last fetched."""
    ensure_repo(repo)

    def output(*args: str) -> str:
        result = _run(repo, *args, check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    commit = output("log", "-1", "--format=%h%x00%cI%x00%s").split("\0")
    counts = output("rev-list", "--left-right", "--count", "HEAD...@{upstream}").split()
    remote = urlsplit(output("remote", "get-url", "origin"))
    if remote.scheme in ("http", "https"):  # may embed a token
        remote = remote._replace(netloc=remote.netloc.rsplit("@", 1)[-1])
    changes = _run(repo, "--no-optional-locks", "status", "--porcelain").stdout
    return {
        "branch": output("symbolic-ref", "--short", "-q", "HEAD") or "(detached)",
        "commit": dict(zip(("hash", "date", "subject"), commit, strict=True))
        if len(commit) == 3
        else None,
        "changes": len(changes.splitlines()),
        "remote": remote.geturl(),
        "ahead": int(counts[0]) if counts else None,
        "behind": int(counts[1]) if counts else None,
    }


def commit_all(repo: Path, message: str) -> str | None:
    """Stage every change and commit. Return the new hash, or None if nothing changed."""
    ensure_repo(repo)
    _run(repo, "add", "--all")
    if _run(repo, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return None
    identity: list[str] = []
    for key, value in zip(("user.name", "user.email"), FALLBACK_IDENTITY, strict=True):
        if _run(repo, "config", key, check=False).returncode != 0:
            identity += ["-c", f"{key}={value}"]
    _run(repo, *identity, "commit", "--quiet", "-m", message)
    return head_commit(repo)


def _sync(repo: Path, auth: GitAuth | None, *args: str) -> SyncResult:
    """Run a network command, reporting failure instead of raising."""
    try:
        ensure_repo(repo)
        result = _run(repo, *args, timeout=NETWORK_TIMEOUT, auth=auth)
    except GitError as exc:
        logger.warning("%s", exc)
        return SyncResult(False, str(exc))
    return SyncResult(True, (result.stdout + result.stderr).strip())


def local_remote(repo: Path) -> str | None:
    """The URL of `origin` if it is a path on this machine."""
    url = _run(repo, "remote", "get-url", "origin", check=False).stdout.strip()
    if url.startswith("file://"):
        return url
    # "host:path" is SSH: a colon before the first slash.
    if not url or "://" in url or ":" in url.split("/", 1)[0]:
        return None
    return url


def push(repo: Path, auth: GitAuth | None = None) -> SyncResult:
    return _sync(repo, auth, "push")


def pull_ff_only(repo: Path, auth: GitAuth | None = None) -> SyncResult:
    try:
        ensure_repo(repo)
        if not _run(repo, "remote").stdout.strip():
            return SyncResult(True, "no remote configured")
    except GitError as exc:
        logger.warning("%s", exc)
        return SyncResult(False, str(exc))
    try:
        _run(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    except GitError:
        return SyncResult(True, "no upstream tracking branch")
    return _sync(repo, auth, "pull", "--ff-only")


def diff_name_status(
    repo: Path, since: str | None, until: str = "HEAD", suffix: str = ".md"
) -> list[Change]:
    """List changed files between two commits; every tracked file at `until` if `since` is None."""
    ensure_repo(repo)
    if since is None:
        if head_commit(repo) is None:
            return []
        out = _run(repo, "ls-tree", "-r", "-z", "--name-only", until).stdout
        return [Change("A", path) for path in out.split("\0") if path.endswith(suffix)]

    out = _run(repo, "diff", "--name-status", "-z", "--find-renames", since, until, "--").stdout
    tokens = iter(out.split("\0"))
    changes: list[Change] = []
    for status in tokens:
        if not status:
            continue
        kind = status[0]
        if kind == "R":
            old, new = next(tokens), next(tokens)
            if old.endswith(suffix) and new.endswith(suffix):
                changes.append(Change("R", new, old))
            elif old.endswith(suffix):
                changes.append(Change("D", old))
            elif new.endswith(suffix):
                changes.append(Change("A", new))
            continue
        path = next(tokens)
        if path.endswith(suffix):
            changes.append(Change("M" if kind == "T" else kind, path))
    return changes
