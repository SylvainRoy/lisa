"""Git operations on the markdown and ontology repositories."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FALLBACK_IDENTITY = ("Lisa", "lisa@localhost")


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class Change:
    status: str  # "A" added, "M" modified, "D" deleted, "R" renamed
    path: str
    old_path: str | None = None


def _run(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"}
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            env=env,
        )
    except OSError as exc:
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
    """Branch, last commit and local changes."""
    ensure_repo(repo)

    def output(*args: str) -> str:
        result = _run(repo, *args, check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    commit = output("log", "-1", "--format=%h%x00%cI%x00%s").split("\0")
    changes = _run(repo, "--no-optional-locks", "status", "--porcelain").stdout
    return {
        "branch": output("symbolic-ref", "--short", "-q", "HEAD") or "(detached)",
        "commit": dict(zip(("hash", "date", "subject"), commit, strict=True))
        if len(commit) == 3
        else None,
        "changes": len(changes.splitlines()),
    }


def commit_all(repo: Path, message: str) -> str | None:
    """Stage every change and commit. Return the new hash, or None if nothing changed."""
    ensure_repo(repo)
    _run(repo, "add", "--all")
    if _run(repo, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return None
    _commit(repo, message)
    return head_commit(repo)


def _commit(repo: Path, message: str, *paths: str) -> None:
    identity: list[str] = []
    for key, value in zip(("user.name", "user.email"), FALLBACK_IDENTITY, strict=True):
        if _run(repo, "config", key, check=False).returncode != 0:
            identity += ["-c", f"{key}={value}"]
    _run(repo, *identity, "commit", "--quiet", "-m", message, *paths)


def tracks_document(repo: Path, path: str) -> bool:
    """Check that HEAD contains a regular file at the literal path."""
    ensure_repo(repo)
    entry = _run(repo, "--literal-pathspecs", "ls-tree", "-z", "HEAD", "--", path).stdout
    return entry.startswith(("100644 blob ", "100755 blob "))


def commit_path(repo: Path, path: str, message: str) -> str | None:
    """Commit only one tracked path, without including other staged changes."""
    if not tracks_document(repo, path):
        raise GitError("The document is not tracked in HEAD")
    literal = f":(literal){path}"
    changed = _run(repo, "diff", "--quiet", "HEAD", "--", literal, check=False)
    if changed.returncode == 0:
        return None
    if changed.returncode != 1:
        raise GitError("Could not compare the document to HEAD")
    _commit(repo, message, "--only", "--", literal)
    return head_commit(repo)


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
