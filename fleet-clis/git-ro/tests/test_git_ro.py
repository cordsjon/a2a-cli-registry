"""git-ro repository containment (US-CLIREG-SHELLUTIL-02).

Runs by explicit path, as fleet-clis/md2pdf/tests do; pyproject testpaths do not
collect it. Every test here is a method of TestContainment, so the story's verify
command runs them all. The allowlists, config preflight and hardening are -03's;
the exit contract details are -06's.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

FLEET = Path(__file__).resolve().parents[2]
GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def _git(*args, cwd=None):
    r = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """Copies of shellutil and git-ro under tmp_path, one policy root, a repo builder
    and a wrapper runner. No env var or argument points guard.py at another policy."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for d in ("shellutil", "git-ro"):
        shutil.copytree(FLEET / d, tmp_path / d,
                        ignore=shutil.ignore_patterns("tests", "__pycache__", "policy.toml"))
    root = tmp_path / "root"
    root.mkdir()

    def write_policy(roots=None):
        roots = [str(root)] if roots is None else [str(r) for r in roots]
        text = f'enabled = true\nroots = {roots!r}\ndeny = ["**/.env", "**/.env.*", "**/*.env"]\n'
        (tmp_path / "shellutil" / "policy.toml").write_text(text.replace("'", '"'))

    def make_repo(path, subject="inside-commit"):
        path.mkdir(parents=True, exist_ok=True)
        _git("init", "-q", str(path))
        (path / "f.txt").write_text("f\n")
        _git("add", "f.txt", cwd=path)
        _git("commit", "-qm", subject, "--", "f.txt", cwd=path)
        return path

    def run(*args, env=None):
        script = tmp_path / "git-ro" / "git-ro.py"
        return subprocess.run([sys.executable, str(script), *args], capture_output=True,
                              text=True, env=env, timeout=30)

    return root, write_policy, make_repo, run


def _refused(r, reason):
    assert r.returncode == 2, (r.returncode, r.stderr)
    assert r.stderr.splitlines()[0] == f"refused: {reason}", r.stderr


class TestContainment:
    # --- --repo and git dir -------------------------------------------------------------
    def test_repo_outside_root_is_containment(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        outside = make_repo(tmp_path / "outside")
        _refused(run("status", "--short", "--repo", str(outside)), "containment")

    def test_gitdir_file_naming_outside_dir_is_containment(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        outside = make_repo(tmp_path / "outside")
        wt = root / "wt"
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {outside / '.git'}\n")
        _refused(run("status", "--short", "--repo", str(wt)), "containment")

    def test_git_file_without_gitdir_line_is_containment(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        m = root / "m"
        m.mkdir()
        (m / ".git").write_text("garbage\n")
        _refused(run("status", "--short", "--repo", str(m)), "containment")

    def test_unreadable_commondir_is_containment(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        cd = repo / ".git" / "commondir"
        cd.write_text(".\n")
        cd.chmod(0o000)
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_unreadable_alternates_is_containment(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        alt = repo / ".git" / "objects" / "info" / "alternates"
        alt.write_text("")
        alt.chmod(0o000)
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_sub_without_git_refuses_before_any_git_subprocess(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        parent = make_repo(tmp_path / "parent")   # top level outside every root
        inroot = parent / "inroot"
        inroot.mkdir()
        write_policy(roots=[inroot])
        sub = inroot / "sub"
        sub.mkdir()
        marker = tmp_path / "git-ran"
        stub = tmp_path / "stub"
        stub.mkdir()
        (stub / "git").write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
        (stub / "git").chmod(0o755)
        env = dict(os.environ, PATH=f"{stub}:{os.environ['PATH']}")
        _refused(run("status", "--short", "--repo", str(sub), env=env), "containment")
        assert not marker.exists(), "a git subprocess ran before containment refused"

    # --- core.worktree ------------------------------------------------------------------
    def test_worktree_value_outside_root_is_containment(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        out = tmp_path / "out-wt"
        out.mkdir()
        _git("config", "core.worktree", str(out), cwd=repo)
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_worktree_value_under_root_runs(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        wt = root / "wt2"
        wt.mkdir()
        _git("config", "core.worktree", str(wt), cwd=repo)
        r = run("status", "--short", "--repo", str(repo))
        assert r.returncode == 0, r.stderr

    def test_second_outside_worktree_value_is_containment(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        inside, out = root / "wt-in", tmp_path / "wt-out"
        inside.mkdir(), out.mkdir()
        with open(repo / ".git" / "config", "a") as fh:
            fh.write(f"[core]\n\tworktree = {inside}\n\tworktree = {out}\n")
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_relative_worktree_resolves_against_git_dir(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "repo")
        (root / "wt").mkdir()      # <repo>/.git/../../wt; against the top level it would leave root
        _git("config", "core.worktree", "../../wt", cwd=repo)
        r = run("status", "--short", "--repo", str(repo))
        assert r.returncode == 0, r.stderr

    def test_submodule_checkout_under_root_runs(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        sub = make_repo(root / "subrepo")
        parent = make_repo(root / "parent")
        r = subprocess.run(["git", *GIT_ID, "-c", "protocol.file.allow=always",
                            "submodule", "add", str(sub), "bsub"],
                           cwd=parent, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        _git("commit", "-qm", "add sub", "--", ".gitmodules", "bsub", cwd=parent)
        r = run("status", "--short", "--repo", str(parent / "bsub"))
        assert r.returncode == 0, r.stderr

    def test_truncated_config_read_is_containment(self, harness):
        # A config larger than the stdout caps could hide a later core.worktree value.
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        pad = "x" * 400
        with open(repo / ".git" / "config", "a") as fh:
            fh.write("[pad]\n")
            for i in range(150):
                fh.write(f"\tk{i} = {pad}\n")
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    # --- alternates ---------------------------------------------------------------------
    def _alt_file(self, repo):
        info = repo / ".git" / "objects" / "info"
        info.mkdir(exist_ok=True)
        return info / "alternates"

    def test_alternates_store_outside_root_is_containment(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        outside = make_repo(tmp_path / "outside")
        self._alt_file(repo).write_text(f"{outside / '.git' / 'objects'}\n")
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_chained_alternate_outside_root_is_containment(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        store1 = root / "store1"
        (store1 / "info").mkdir(parents=True)
        (store1 / "info" / "alternates").write_text(f"{tmp_path / 'outside-store'}\n")
        (tmp_path / "outside-store").mkdir()
        self._alt_file(repo).write_text(f"{store1}\n")
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_chain_of_six_stores_is_containment(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        stores = [root / f"s{i}" for i in range(1, 7)]
        for i, s in enumerate(stores):
            (s / "info").mkdir(parents=True)
            if i + 1 < len(stores):
                (s / "info" / "alternates").write_text(f"{stores[i + 1]}\n")
        self._alt_file(repo).write_text(f"{stores[0]}\n")
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_quoted_alternates_line_is_containment(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        self._alt_file(repo).write_text(f'"{root / "s1"}"\n')
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_shared_clone_under_root_runs_and_1_is_not_path_checked(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        clone = root / "clone"
        _git("clone", "-q", "--shared", str(repo), str(clone))
        r = run("log", "--oneline", "-n", "1", "--repo", str(clone))
        assert r.returncode == 0, r.stderr
        assert "inside-commit" in r.stdout

    # --- object store -------------------------------------------------------------------
    def test_symlinked_object_store_is_containment(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        outside = make_repo(tmp_path / "outside")
        objects = repo / ".git" / "objects"
        shutil.rmtree(objects)
        objects.symlink_to(outside / ".git" / "objects")
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    def test_symlink_inside_pack_is_containment(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        target = tmp_path / "elsewhere"
        target.mkdir()
        pack = repo / ".git" / "objects" / "pack"
        pack.mkdir(exist_ok=True)
        (pack / "evil").symlink_to(target)
        _refused(run("status", "--short", "--repo", str(repo)), "containment")

    # --- env ----------------------------------------------------------------------------
    PLANTED = {"GIT_DIR": "x", "GIT_WORK_TREE": "x", "GIT_OBJECT_DIRECTORY": "x",
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": "x", "GIT_CONFIG_PARAMETERS": "x"}

    def test_env_builder_plants_do_not_survive(self, harness, monkeypatch, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        for k, v in self.PLANTED.items():
            monkeypatch.setenv(k, v)
        spec = importlib.util.spec_from_file_location("git_ro", tmp_path / "git-ro" / "git-ro.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        env = mod.build_env(str(repo))
        assert env["GIT_CEILING_DIRECTORIES"] == str(root)
        assert not set(self.PLANTED) & set(env)

    def test_caller_git_dir_has_no_effect(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        outside = make_repo(tmp_path / "outside", subject="outside-commit")
        env = dict(os.environ, GIT_DIR=str(outside / ".git"))
        r = run("log", "--oneline", "-n", "1", "--repo", str(repo), env=env)
        assert r.returncode == 0, r.stderr
        assert "inside-commit" in r.stdout and "outside-commit" not in r.stdout

    # --- argv forms ---------------------------------------------------------------------
    @pytest.mark.parametrize("argv", [("status",), ("branch",), ("log", "--oneline")])
    def test_other_forms_that_pass_containment_are_usage(self, harness, argv):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        _refused(run(*argv, "--repo", str(repo)), "usage")

    @pytest.mark.parametrize("argv", [(), ("--short",), ("status", "--short"),
                                      ("status", "--short", "--repo", "a", "--repo", "b")])
    def test_missing_or_repeated_repo_is_usage(self, harness, argv):
        root, write_policy, make_repo, run = harness
        write_policy()
        _refused(run(*argv), "usage")
