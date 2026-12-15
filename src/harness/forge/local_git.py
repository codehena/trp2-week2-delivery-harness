"""A product's home on disk: a git repository the harness commits to under its own identity.

M2 keeps the repository local; M3 pushes it through the GitHub App (or to SIMHOURS_GIT_REMOTE in the
sandbox) and opens the issues each commit names. Releases are exported from commits into their own
folders, so a running version never sees later edits.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

HARNESS_NAME = os.environ.get("HARNESS_GIT_NAME", "trp2-harness[bot]")
HARNESS_EMAIL = os.environ.get("HARNESS_GIT_EMAIL", "trp2-harness-bot@users.noreply.github.com")
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", "*.sqlite3*")


async def git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": HARNESS_NAME,
        "GIT_AUTHOR_EMAIL": HARNESS_EMAIL,
        "GIT_COMMITTER_NAME": HARNESS_NAME,
        "GIT_COMMITTER_EMAIL": HARNESS_EMAIL,
    }
    process = await asyncio.create_subprocess_exec(
        "git", "-C", str(repo), *args, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {err.decode(errors='replace').strip()}")
    return out.decode().strip()


class ProductRepo:
    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "repo"
        self.releases = root / "releases"

    async def init(self) -> None:
        if (self.repo / ".git").exists():
            return
        self.repo.mkdir(parents=True, exist_ok=True)
        await git(self.repo, "init", "-q", "-b", "main")
        await git(self.repo, "config", "core.autocrlf", "false")

    def copy_tree(self, source: Path, relative: str) -> None:
        target = self.repo / relative
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target, ignore=IGNORE)

    def write(self, relative: str, text: str) -> None:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    async def commit(self, message: str) -> str:
        await git(self.repo, "add", "-A")
        status = await git(self.repo, "status", "--porcelain")
        if status:
            await git(self.repo, "commit", "-q", "-m", message)
        return await git(self.repo, "rev-parse", "HEAD")

    async def export(self, version: str, commit: str) -> Path:
        """Copy the tree at `commit` into releases/<version> (fresh)."""
        target = self.releases / version
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        archive = self.root / f"{version}.tar"
        await git(self.repo, "archive", "--format=tar", "-o", str(archive), commit)
        shutil.unpack_archive(str(archive), str(target))
        archive.unlink()
        return target
