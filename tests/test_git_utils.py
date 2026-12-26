import subprocess

import pytest

from lisa.common import git_utils
from lisa.common.git_utils import Change, GitError


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def make_repo(path):
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    return path


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo")


def test_commit_all_without_configured_identity(repo):
    assert git_utils.head_commit(repo) is None
    assert git_utils.diff_name_status(repo, None) == []
    (repo / "a.md").write_text("a")

    commit = git_utils.commit_all(repo, "add a")

    assert commit == git_utils.head_commit(repo)
    assert git_utils.commit_all(repo, "nothing") is None


def test_diff_full_scan_and_incremental(repo):
    (repo / "keep.md").write_text("keep\n" * 5)
    (repo / "gone.md").write_text("gone")
    (repo / "Relevé été.md").write_text("original content\n" * 5)
    (repo / "to_txt.md").write_text("becomes text\n" * 7)
    (repo / "image.png").write_text("x")
    first = git_utils.commit_all(repo, "first")

    assert sorted(c.path for c in git_utils.diff_name_status(repo, None)) == [
        "Relevé été.md",
        "gone.md",
        "keep.md",
        "to_txt.md",
    ]

    (repo / "keep.md").write_text("changed")
    (repo / "gone.md").unlink()
    (repo / "sub dir").mkdir()
    (repo / "Relevé été.md").rename(repo / "sub dir" / "Relevé 2024.md")
    (repo / "to_txt.md").rename(repo / "to_txt.txt")
    (repo / "new.md").write_text("brand new")
    git_utils.commit_all(repo, "second")

    assert sorted(git_utils.diff_name_status(repo, first), key=lambda c: c.path) == [
        Change("D", "gone.md"),
        Change("M", "keep.md"),
        Change("A", "new.md"),
        Change("R", "sub dir/Relevé 2024.md", "Relevé été.md"),
        Change("D", "to_txt.md"),
    ]


def test_unknown_since_commit_raises(repo):
    (repo / "a.md").write_text("a")
    git_utils.commit_all(repo, "a")

    with pytest.raises(GitError):
        git_utils.diff_name_status(repo, "0" * 40)


def test_directory_inside_another_repo_is_rejected(repo):
    nested = repo / "lisa-data" / "markdown"
    nested.mkdir(parents=True)
    (nested / "a.md").write_text("a")

    with pytest.raises(GitError, match="not a git repository"):
        git_utils.commit_all(nested, "must not commit into the parent")
