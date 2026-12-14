"""git-ro repository containment (US-CLIREG-SHELLUTIL-02) and surface
(US-CLIREG-SHELLUTIL-03: TestAllowlists, TestPreflight).

Runs by explicit path, as fleet-clis/md2pdf/tests do; pyproject testpaths do not
collect it. Each story's verify command runs one class: TestContainment (-02),
TestAllowlists (-03 AC-01), TestPreflight (-03 AC-02). The exit contract details
are -06's; the AC-07 row-detail assertions are -07's.
"""
from __future__ import annotations

import importlib.util
import os
import re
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

    def write_policy(roots=None, deny=None):
        roots = [str(root)] if roots is None else [str(r) for r in roots]
        deny = ["**/.env", "**/.env.*", "**/*.env"] if deny is None else deny
        text = f'enabled = true\nroots = {roots!r}\ndeny = {deny!r}\n'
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
    @pytest.mark.parametrize("argv,reason", [(("fetch",), "usage"),
                                             (("push", "origin"), "usage"),
                                             (("log", "--follow"), "option")])
    def test_non_allowlisted_forms_are_refused(self, harness, argv, reason):
        # Until -03 these asserted the interim stub's `usage`; the allowlists make
        # `status`, `branch` and `log --oneline` legal, so the pinned forms moved
        # to ones outside every allowlist. The count of TestContainment stays 28.
        # An unknown subcommand is `usage` unless a - token follows (06 AC-02).
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        _refused(run(*argv, "--repo", str(repo)), reason)

    # A leading `-` token is `option` since US-CLIREG-SHELLUTIL-06 (this AC's interim rule
    # made it `usage`); its case moved to a missing --repo value, so the count stays 28.
    @pytest.mark.parametrize("argv", [(), ("status", "--repo"), ("status", "--short"),
                                      ("status", "--short", "--repo", "a", "--repo", "b")])
    def test_missing_or_repeated_repo_is_usage(self, harness, argv):
        root, write_policy, make_repo, run = harness
        write_policy()
        _refused(run(*argv), "usage")


# --- US-CLIREG-SHELLUTIL-03 -------------------------------------------------------------

SYNOPSIS = ("usage: git-ro.py <status|log|diff|show|branch> --repo <path>"
            " [options] [revision ...] [-- <path> ...]")
SECRET = "S3CRET-LINE-ec51"
MARKER_RE = r"\[truncated: \d+ lines / \d+ bytes omitted\]"


def _env_repo(make_repo, path):
    """Three commits: f.txt; add .env + change f.txt; change .env only."""
    repo = make_repo(path)
    (repo / ".env").write_text(f"{SECRET}-one\n")
    (repo / "f.txt").write_text("v2\n")
    _git("add", ".env", "f.txt", cwd=repo)
    _git("commit", "-qm", "add env", "--", ".env", "f.txt", cwd=repo)
    (repo / ".env").write_text(f"{SECRET}-two\n")
    _git("add", ".env", cwd=repo)
    _git("commit", "-qm", "change env", "--", ".env", cwd=repo)
    return repo


class TestAllowlists:
    # --- option, subcommand and positional refusals (exit 2) -----------------------------
    @pytest.mark.parametrize("argv", [("status", "-C", "."), ("status", "-c", "x=y"),
                                      ("log", "--git-dir=/x"), ("log", "--output=/x"),
                                      ("diff", "--ext-diff"), ("diff", "--textconv"),
                                      ("diff", "--no-index"), ("branch", "-D", "x"),
                                      ("show", "HEAD:.env"), ("show", ":.env")])
    def test_disallowed_forms_exit_2(self, harness, argv):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = _env_repo(make_repo, root / "r")
        r = run(*argv, "--repo", str(repo))
        assert r.returncode == 2, (r.returncode, r.stderr)

    @pytest.mark.parametrize("argv,token", [(("log", "-n", "501"), "-n 501"),
                                            (("log", "-n5"), "-n5"),
                                            (("log", "-n", "0"), "-n 0"),
                                            (("diff", "-U", "21"), "-U 21"),
                                            (("log", "--max-count", "5"), "--max-count")])
    def test_option_refusals_name_the_token(self, harness, argv, token):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        r = run(*argv, "--repo", str(repo))
        _refused(r, "option")
        assert r.stderr.splitlines()[1] == f"token: {token}", r.stderr

    def test_missing_repo_is_usage_with_synopsis(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        r = run("status")
        _refused(r, "usage")
        assert r.stderr.splitlines()[1] == SYNOPSIS, r.stderr

    @pytest.mark.parametrize("argv", [("status", "--porcelain"), ("status", "-s", "-b"),
                                      ("status", "--untracked-files=no"),
                                      ("log", "--oneline", "-n", "5"),
                                      ("log", "--max-count=5", "--stat"),
                                      ("log", "--since=2000-01-01", "--author=t", "--grep=c"),
                                      ("log", "--pretty=medium", "-p"),
                                      ("diff", "--stat", "-U", "3"),
                                      ("diff", "--name-only", "--cached"),
                                      ("show", "--stat", "--pretty=short"),
                                      ("branch", "-a", "-r", "-v", "--list")])
    def test_allowlisted_spellings_run(self, harness, argv):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        r = run(*argv, "--repo", str(repo))
        assert r.returncode == 0, (argv, r.stderr)

    # --- denied history ------------------------------------------------------------------
    def test_show_log_diff_hide_denied_content(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = _env_repo(make_repo, root / "r")
        for argv in (("show", "HEAD"), ("log", "-p"), ("diff", "HEAD~1")):
            r = run(*argv, "--repo", str(repo))
            assert r.returncode == 0, (argv, r.stderr)
            assert SECRET not in r.stdout, argv

    def test_blob_reads_are_refused(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = _env_repo(make_repo, root / "r")
        blob = _git("rev-parse", "HEAD:.env", cwd=repo).stdout.strip()
        _git("tag", "-a", "blobtag", "-m", "t", blob, cwd=repo)
        for rev in (blob, blob[:4], "blobtag"):
            r = run("show", rev, "--repo", str(repo))
            _refused(r, "option")
            assert SECRET not in r.stdout, rev

    def test_show_tree_runs_without_content(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = _env_repo(make_repo, root / "r")
        r = run("show", "HEAD^{tree}", "--repo", str(repo))
        assert r.returncode == 0, r.stderr
        assert SECRET not in r.stdout

    def test_tag_of_head_and_range_run(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = _env_repo(make_repo, root / "r")
        _git("tag", "-a", "headtag", "-m", "t", "HEAD", cwd=repo)
        r = run("show", "headtag", "--repo", str(repo))
        assert r.returncode == 0, r.stderr
        r = run("log", "--oneline", "HEAD~1..HEAD", "--repo", str(repo))
        assert r.returncode == 0, r.stderr

    def test_unresolvable_name_is_option(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        r = run("log", "nosuchref", "--repo", str(repo))
        _refused(r, "option")
        assert r.stderr.splitlines()[1] == "token: nosuchref", r.stderr

    # --- paths ---------------------------------------------------------------------------
    def test_glob_path_refused_and_denied_path_is_deny(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = _env_repo(make_repo, root / "r")
        _refused(run("log", "--oneline", "--repo", str(repo), "--", "f*.txt"), "option")
        _refused(run("log", "--oneline", "--repo", str(repo), "--", str(repo / ".env")),
                 "deny")

    # --- prefix deny ---------------------------------------------------------------------
    def test_prefix_deny_inside_repo_hides_its_file(self, harness):
        root, write_policy, make_repo, run = harness
        repo = make_repo(root / "r")
        (repo / "secret").mkdir()
        (repo / "secret" / "notes.txt").write_text(f"{SECRET}-notes\n")
        _git("add", "secret/notes.txt", cwd=repo)
        _git("commit", "-qm", "notes", "--", "secret/notes.txt", cwd=repo)
        write_policy(deny=["**/.env", f"{repo}/secret/**"])
        for argv in (("show", "HEAD"), ("log", "-p")):
            r = run(*argv, "--repo", str(repo))
            assert r.returncode == 0, (argv, r.stderr)
            assert SECRET not in r.stdout, argv

    def test_prefix_deny_containing_repo_refuses_deny(self, harness):
        root, write_policy, make_repo, run = harness
        repo = make_repo(root / "r")
        write_policy(deny=[f"{repo}/**"])
        _refused(run("status", "--short", "--repo", str(repo)), "deny")


class TestPreflight:
    # --- repo-config preflight -------------------------------------------------------------
    def test_local_hookspath_runs(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        (repo / "hooks").mkdir()
        _git("config", "core.hooksPath", str(repo / "hooks"), cwd=repo)
        r = run("status", "--short", "--repo", str(repo))
        assert r.returncode == 0, r.stderr

    def test_embedded_repo_filter_not_run(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        outer = make_repo(root / "outer")
        inner = make_repo(outer / "emb")
        marker = tmp_path / "filter-ran"
        (inner / ".gitattributes").write_text("g.txt filter=z\n")
        (inner / "g.txt").write_text("v1\n")
        _git("add", ".gitattributes", "g.txt", cwd=inner)
        _git("commit", "-qm", "attrs", "--", ".gitattributes", "g.txt", cwd=inner)
        _git("config", "filter.z.clean", f"touch {marker}", cwd=inner)
        (inner / "g.txt").write_text("v2\n")
        _git("add", "emb", cwd=outer)
        _git("commit", "-qm", "emb", "--", "emb", cwd=outer)
        for argv in (("status", "--short"), ("diff",)):
            r = run(*argv, "--repo", str(outer))
            assert r.returncode == 0, (argv, r.stderr)
        assert not marker.exists(), "an embedded repository's clean filter ran"

    @pytest.mark.parametrize("key", ["filter.x.clean", "core.fsmonitor", "diff.external"])
    def test_planted_local_key_refused(self, harness, tmp_path, key):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        marker = tmp_path / "key-ran"
        _git("config", key, f"touch {marker}", cwd=repo)
        r = run("status", "--short", "--repo", str(repo))
        _refused(r, "repo_config")
        assert r.stderr.splitlines()[1] == f"keys: {key}", r.stderr
        assert str(marker) not in r.stderr, "a config value leaked into stderr"
        assert not marker.exists()

    def test_worktree_scope_key_refused(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        marker = tmp_path / "wt-ran"
        _git("config", "extensions.worktreeConfig", "true", cwd=repo)
        _git("config", "--worktree", "filter.y.clean", f"touch {marker}", cwd=repo)
        r = run("status", "--short", "--repo", str(repo))
        _refused(r, "repo_config")
        assert "filter.y.clean" in r.stderr.splitlines()[1], r.stderr
        assert not marker.exists()

    def test_malformed_config_is_unreadable(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        with open(repo / ".git" / "config", "a") as fh:
            fh.write("[core\n")
        r = run("status", "--short", "--repo", str(repo))
        _refused(r, "repo_config")
        assert r.stderr.splitlines()[1] == "keys: <unreadable>", r.stderr
        assert r.stdout == "", "a call subprocess ran after an unreadable preflight"

    def test_partial_clone_refused_and_fetches_nothing(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        origin = make_repo(tmp_path / "origin")  # outside every root
        _git("config", "uploadpack.allowFilter", "true", cwd=origin)
        clone = root / "pclone"
        _git("clone", "-q", "--filter=blob:none", f"file://{origin}", str(clone))
        # git 2.53 writes only remote.origin.promisor (+ partialclonefilter) on a
        # blob:none clone; extensions.partialclone is the older spelling an upgraded
        # partial clone still carries. Planting it proves both refused-key patterns.
        _git("config", "extensions.partialClone", "origin", cwd=clone)
        before = _git("count-objects", "-v", cwd=clone).stdout
        r = run("show", "HEAD", "--repo", str(clone))
        _refused(r, "repo_config")
        keys = r.stderr.splitlines()[1]
        assert keys.startswith("keys: "), r.stderr
        assert "extensions.partialclone" in keys and "remote.origin.promisor" in keys
        after = _git("count-objects", "-v", cwd=clone).stdout
        assert before == after, "the refused call fetched objects"

    # --- output caps -----------------------------------------------------------------------
    def test_line_cap_marker_at_line_2001(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = root / "many"
        repo.mkdir()
        _git("init", "-q", str(repo))
        head = subprocess.run(["git", "symbolic-ref", "HEAD"], cwd=repo,
                              capture_output=True, text=True).stdout.strip()
        parts = []
        for i in range(2100):
            msg = f"c{i}\n"
            body = f"v{i}\n"  # a distinct blob per commit: identical trees would be
            parts += [f"commit {head}",  # simplified away by log's pathspec walk
                      "committer t <t@example.invalid> 1700000000 +0000",
                      f"data {len(msg)}", msg.rstrip("\n"),
                      "M 100644 inline f.txt", f"data {len(body)}", body.rstrip("\n"), ""]
        r = subprocess.run(["git", "fast-import", "--quiet"], cwd=repo,
                           input="\n".join(parts) + "\n", capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        genv = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        plain = subprocess.run(["git", "log", "--oneline"], cwd=repo,
                               capture_output=True, env=genv).stdout
        kept = plain.splitlines(keepends=True)[:2000]
        omitted = len(plain) - sum(map(len, kept))
        r = run("log", "--oneline", "--repo", str(repo))
        assert r.returncode == 0, r.stderr
        lines = r.stdout.splitlines()
        assert len(lines) == 2001
        assert lines[2000] == f"[truncated: 100 lines / {omitted} bytes omitted]", lines[2000]

    def test_byte_cap_marker_on_show(self, harness):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "big")
        (repo / "big.txt").write_text(("y" * 999 + "\n") * 100)
        _git("add", "big.txt", cwd=repo)
        _git("commit", "-qm", "big", "--", "big.txt", cwd=repo)
        r = run("show", "HEAD", "--repo", str(repo))
        assert r.returncode == 0, r.stderr
        lines = r.stdout.splitlines()
        assert re.fullmatch(MARKER_RE, lines[-1]), lines[-1]
        body = r.stdout[: r.stdout.rindex("[truncated")]
        assert len(body.encode()) <= 48_000

    # --- env and version floor --------------------------------------------------------------
    def test_build_env_is_reduced(self, harness, monkeypatch, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        repo = make_repo(root / "r")
        monkeypatch.setenv("LC_ALL", "C")  # a caller var outside the kept set
        spec = importlib.util.spec_from_file_location("git_ro_env",
                                                      tmp_path / "git-ro" / "git-ro.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        env = mod.build_env(str(repo))
        fixed = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                 "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}
        for k, v in fixed.items():
            assert env[k] == v
        assert env["GIT_CEILING_DIRECTORIES"] == str(root)
        assert set(env) <= {"PATH", "HOME", "LANG", "GIT_CEILING_DIRECTORIES", *fixed}
        assert "LC_ALL" not in env

    def test_version_floor_warning(self, harness, tmp_path):
        root, write_policy, make_repo, run = harness
        write_policy()
        stub = tmp_path / "fakegit"
        stub.mkdir()
        (stub / "git").write_text("#!/bin/sh\necho 'git version 2.39.5'\n")
        (stub / "git").chmod(0o755)
        adapter = tmp_path / "adapter.py"
        adapter.write_text(
            "import re\n"
            'A = re.compile(r"^[ \\t]*EXIT=(-?\\d+)[ \\t]*$")\n'
            'B = re.compile(r"\\.[ \\t]+EXIT=(-?\\d+)\\s*\\Z")\n')
        cfg = tmp_path / "config.yaml"
        cfg.write_text("tool_output: {}\n")
        env = dict(os.environ, PATH=f"{stub}:{os.environ['PATH']}",
                   SHELLUTIL_ADAPTER_CLI_REGISTRY=str(adapter),
                   SHELLUTIL_HERMES_CONFIG=str(cfg))
        r = run("--self-check", env=env)
        assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
        assert "WARNING git 2.39.5 is older than the tested 2.53" in r.stdout
        assert "self-check: 1 warning(s)" in r.stdout
