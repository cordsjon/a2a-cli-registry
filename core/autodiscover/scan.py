"""Detect CLIs by reading source, never by running it.

Importing a candidate to ask it what it is would execute module-level code in
the operator's shell: the one thing a watch job must not do. Everything here
goes through `ast.parse`, and the classifier is the registry's existing
`core/prober/standalone.py` [TENET: repurpose-before-build] -- this module
adds only what that one lacks: a pre-parse that turns a SyntaxError into a
named scan error instead of failing open, command-group extraction, and
argparse `description=` / `add_parser` harvesting.
"""
import ast
import hashlib
import os
from dataclasses import dataclass, field

from core.autodiscover.audit import _escape_control
from core.prober.standalone import (
    classify_standalone,
    _call_name,
    _decorator_name,
    _has_main_guard,
)

#: Command group recorded for a plain `if __name__ == "__main__":` argparse CLI.
MAIN_GROUP = "__main__"

#: Constructors that make a typer/click command group.
_GROUP_CTORS = {"Typer", "Group"}

#: `help_text` is an operator-facing description, not documentation; the
#: length cap is `register_cli.py`'s, so an approved row's description looks
#: like a hand-registered one. The cap is applied AFTER control-character
#: escaping, so it bounds what is actually stored.
_HELP_MAX = 400


#: What "this file cannot be read or parsed" raises. The three the AC names
#: are SyntaxError, ValueError and RecursionError; the set is wider because
#: CPython's own parser does not keep to them, and a type missing here is not
#: a per-project scan error but a crash of the whole run:
#:
#:   `1` + `+1` * 100_000   -> RecursionError (ast construction)
#:   `-` * 10_000 + `1`     -> MemoryError    ("Parser stack overflowed")
#:   source with a NUL byte -> ValueError on <=3.11, SyntaxError on 3.13
#:
#: MemoryError is caught deliberately. Normally it means the process is out of
#: memory and swallowing it hides that, but the parser raises this same type
#: for "source too complex" on a machine with memory to spare -- and the
#: alternative is one pathological file in one project aborting a fleet-wide
#: scan. The blast radius stays one project: its scan error retires nothing.
_SCAN_FAILURES = (OSError, SyntaxError, ValueError, RecursionError, MemoryError)


@dataclass(frozen=True)
class Detected:
    cli_identity: str
    project: str
    path: str                     # configured form: <projects_root>/<project>/<relpath>
    relpath: str
    command_group: str
    help_text: str
    subcommands: tuple[str, ...]
    content_sha256: str
    default_slug: str


@dataclass
class ProjectScan:
    project: str
    detected: list[Detected] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    #: {"project", "error_class", "message"} -- the scan FAILED. A failed scan
    #: retires nothing: "I could not look" must never read as "it is gone".
    error: dict | None = None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _inside(root_real: str, candidate: str) -> bool:
    """True when `candidate` resolves inside `root_real`.

    Both sides are realpath'd: the live `~/projects` is itself a symlink, so
    comparing a configured path against a resolved one would call every
    project an escape.
    """
    target = os.path.realpath(candidate)
    return target == root_real or target.startswith(root_real + os.sep)


def candidates(project_root: str) -> list[dict]:
    """Candidate files for one project, as {"relpath"} or {"relpath", "reason"}.

    Two shapes, matching how CLIs are actually written here: everything under
    `scripts/`, plus `cli*.py` directly inside a top-level package (a
    directory with `__init__.py`). A reason means the entry escapes the
    project root through a symlink; it is neither read nor descended.
    """
    root_real = os.path.realpath(project_root)
    out: list[dict] = []
    seen: set[str] = set()

    def _add(abs_path: str) -> None:
        rel = os.path.relpath(abs_path, project_root)
        if rel in seen:
            return
        seen.add(rel)
        if not _inside(root_real, abs_path):
            out.append({"relpath": rel, "reason": "outside_project_root"})
        else:
            out.append({"relpath": rel})

    scripts_dir = os.path.join(project_root, "scripts")
    if os.path.isdir(scripts_dir):
        for dirpath, dirnames, filenames in os.walk(scripts_dir):
            # Prune escaping directories BEFORE descending: a dir symlink out
            # of the tree must not have its contents read at all.
            kept = []
            for d in sorted(dirnames):
                full = os.path.join(dirpath, d)
                if _inside(root_real, full):
                    kept.append(d)
                else:
                    _add(full)
            dirnames[:] = kept
            for name in sorted(filenames):
                if name.endswith(".py"):
                    _add(os.path.join(dirpath, name))

    try:
        entries = sorted(os.listdir(project_root))
    except OSError:
        entries = []
    for name in entries:
        if name == "scripts":
            continue
        pkg = os.path.join(project_root, name)
        if not os.path.isdir(pkg) or not os.path.isfile(os.path.join(pkg, "__init__.py")):
            continue
        for fname in sorted(os.listdir(pkg)):
            if fname.startswith("cli") and fname.endswith(".py"):
                _add(os.path.join(pkg, fname))
    return out


def _const_str(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _kwarg_str(call: ast.Call, name: str) -> str | None:
    for kw in call.keywords:
        if kw.arg == name:
            return _const_str(kw.value)
    return None


def _first_paragraph(doc: str) -> str:
    """register_cli.py's docstring rule, re-implemented rather than imported:
    the registry must not import 00_Governance code."""
    para = doc.strip().split("\n\n", 1)[0]
    return " ".join(para.split())[:_HELP_MAX]


def _command_group(tree: ast.Module) -> str:
    """The name a typer/click group is bound to, else `__main__`.

    Identity carries the group so one file exposing two groups proposes two
    entries, and so renaming the variable is a new proposal rather than a
    silent metadata edit.
    """
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if _call_name(node.value) in _GROUP_CTORS:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        return target.id
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if _decorator_name(dec) == "group":
                    return node.name
    return MAIN_GROUP


def _group_help(tree: ast.Module, group: str) -> str | None:
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if _call_name(node.value) in _GROUP_CTORS:
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == group:
                        return _kwarg_str(node.value, "help")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == group:
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and _decorator_name(dec) == "group":
                    help_kw = _kwarg_str(dec, "help")
                    if help_kw is not None:
                        return help_kw
            return ast.get_docstring(node) and _first_paragraph(ast.get_docstring(node))
    return None


def _parser_description(tree: ast.Module) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "ArgumentParser":
            return _kwarg_str(node, "description")
    return None


def _subcommands(tree: ast.Module, group: str) -> tuple[str, ...]:
    """argparse `add_parser("x")` names, plus typer/click `@<group>.command`
    function names. Metadata only -- nothing dispatches on it."""
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "add_parser":
            if node.args:
                value = _const_str(node.args[0])
                if value:
                    names.append(value)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                if (isinstance(target, ast.Attribute) and target.attr == "command"
                        and isinstance(target.value, ast.Name) and target.value.id == group):
                    names.append(node.name)
    seen: set[str] = set()
    ordered = []
    for n in names:
        if n not in seen:
            seen.add(n)
            ordered.append(n)
    return tuple(ordered)


def _default_slug(relpath: str) -> str:
    """`scripts/foo_cli.py` -> `foo_cli`; `scripts/a/foo_cli.py` -> `foo_cli`;
    `pkgx/cli_main.py` -> `pkgx`.

    A package's `cli*.py` is the package's entrypoint, so the package name is
    what an operator would type. Everything under `scripts/` is named by its
    filename at ANY depth: keying on the immediate parent directory instead
    would make the slug follow the directory, so moving `scripts/a/foo_cli.py`
    to `scripts/b/` would derive `b` where it derived `a` -- a second `cli` row
    for one tool, which is the whole failure AC-04's slug continuity exists to
    prevent. `candidates()` yields exactly these two shapes, so the first path
    component decides which rule applies.
    """
    parts = relpath.replace(os.sep, "/").split("/")
    if len(parts) == 1 or parts[0] == "scripts":
        return os.path.splitext(parts[-1])[0]
    return parts[0]


def detect_file(project: str, project_root: str, projects_root: str, relpath: str):
    """Return a `Detected`, or a skip dict `{cli_identity_or_project, reason}`.

    Raises on parse failure: the caller turns that into the project's scan
    error. `classify_standalone` fails OPEN (any parse error reads as
    "standalone"), so parsing here first is what keeps a broken file from
    being proposed as a CLI.
    """
    abs_path = os.path.join(project_root, relpath)
    with open(abs_path, "rb") as fh:
        raw = fh.read()
    sha = _sha256(raw)
    tree = ast.parse(raw.decode("utf-8", errors="replace"))

    kind = classify_standalone(abs_path)
    if kind in ("subapp", "no_parser"):
        return {"cli_identity_or_project": f"{project}:{relpath}",
                "reason": f"not_standalone:{kind}"}
    if not _has_main_guard(tree):
        return {"cli_identity_or_project": f"{project}:{relpath}",
                "reason": "no_main_guard"}

    group = _command_group(tree)
    if group == MAIN_GROUP:
        help_text = _parser_description(tree)
    else:
        help_text = _group_help(tree, group)
    if not help_text:
        doc = ast.get_docstring(tree) or ""
        help_text = _first_paragraph(doc) if doc else ""

    return Detected(
        cli_identity=f"{project}:{relpath}:{group}",
        project=project,
        path=os.path.join(projects_root, project, relpath),
        relpath=relpath,
        command_group=group,
        # Escaped HERE, where the string enters the registry, not where it is
        # printed. `proposals --list` escapes for the terminal, so an unescaped
        # store means the operator approves `wipe\x1b[2Jscreen` while the row
        # holds a real ESC that `search_cli_catalog` then serves to an agent.
        # AC-01 (US-CLIREG-AUTODISCOVER-03) requires the stored description to
        # be exactly the text the listing showed.
        help_text=_escape_control(help_text)[:_HELP_MAX],
        subcommands=_subcommands(tree, group),
        content_sha256=sha,
        default_slug=_default_slug(relpath),
    )


def scan_project(project: str, projects_root: str) -> ProjectScan:
    """Scan one project. A read or parse failure ends the scan for THIS
    project only; the other projects' results stand (failure isolation)."""
    result = ProjectScan(project=project)
    project_root = os.path.join(projects_root, project)
    if not os.path.isdir(project_root):
        result.error = {"project": project, "error_class": "FileNotFoundError",
                        "message": f"project root not found: {project}"}
        return result
    try:
        found = candidates(project_root)
    except OSError as exc:
        result.error = {"project": project, "error_class": type(exc).__name__,
                        "message": str(exc)}
        return result

    for entry in found:
        relpath = entry["relpath"]
        if "reason" in entry:
            result.skipped.append({"cli_identity_or_project": f"{project}:{relpath}",
                                   "reason": entry["reason"]})
            continue
        try:
            outcome = detect_file(project, project_root, projects_root, relpath)
        except _SCAN_FAILURES as exc:
            # The project's scan FAILED. Message only, never a traceback: the
            # record is read by an operator, and a traceback would quote
            # source lines of a file the registry has no business echoing.
            result.detected.clear()
            result.skipped.clear()
            result.error = {"project": project, "error_class": type(exc).__name__,
                            "message": str(exc).splitlines()[0] if str(exc) else ""}
            return result
        if isinstance(outcome, dict):
            result.skipped.append(outcome)
        else:
            result.detected.append(outcome)
    return result
