"""Config ingress for autodiscover: the `[autodiscover]` TOML table and the
project registry it points at.

Every path a scan walks comes from here, and nothing in this package
hardcodes a path into 00_Governance: the operator's config names the
registry and the projects root, and the tests name fixture copies of both.
"""
import os
from dataclasses import dataclass


class ConfigError(Exception):
    """A config that cannot be used. Surfaces as one stderr line and exit 2,
    with no audit record: a run that never had a valid config never started."""


@dataclass(frozen=True)
class AutodiscoverConfig:
    project_registry: str      # expanduser'd path to the PROJECT_REGISTRY.md
    projects_root: str         # expanduser'd, otherwise the configured form


_REQUIRED = ("project_registry", "projects_root")


def load_autodiscover_config(cfg: dict) -> AutodiscoverConfig:
    """Read the `[autodiscover]` table. A missing key is a ConfigError naming
    it, not a silent default: a scan with a guessed projects_root would walk
    the wrong tree and retire every entry it failed to find."""
    table = cfg.get("autodiscover") or {}
    missing = [k for k in _REQUIRED if not table.get(k)]
    if missing:
        raise ConfigError(
            "config: [autodiscover] is missing " + ", ".join(missing))
    return AutodiscoverConfig(
        project_registry=os.path.expanduser(str(table["project_registry"])),
        projects_root=os.path.expanduser(str(table["projects_root"])),
    )


def is_valid_project_name(name: str) -> bool:
    """One path component that stays inside projects_root.

    The name is joined onto projects_root, so `..`, a separator or an
    absolute path would escape it. Checked BEFORE the lock and before the DB
    opens, so a bad name costs nothing.
    """
    if not name or name in (".", ".."):
        return False
    if "/" in name or "\\" in name:
        return False
    if os.path.isabs(name):
        return False
    return name == os.path.basename(name)


_ACTIVE_HEADING = "## Active Projects"


def read_project_registry(path: str) -> tuple[list[str], list[str]]:
    """Parse the `## Active Projects` markdown table.

    Returns (valid names in table order, invalid rows unchanged). Four more
    tables follow under other headings in the live registry (Side Projects,
    Research, Legacy, Archived), so parsing stops at the next `## ` line —
    otherwise an archived project would be scanned and its entries kept alive.

    A missing heading or an empty table yields ([], []); the caller decides
    that this ends the run `failed` rather than retiring everything.

    An unreadable file raises OSError, NOT ConfigError: the keys were present,
    so the run started, and a registry that yields no project is a `failed`
    run with a record (US-CLIREG-AUTODISCOVER-06 AC-01). As a ConfigError it
    would exit 2 with no record, and a scheduled run against a moved registry
    would starve without the starvation header ever counting it.
    """
    with open(path, "r", encoding="utf-8") as fh:
        lines = fh.read().splitlines()

    valid: list[str] = []
    invalid: list[str] = []
    in_table = False
    for line in lines:
        if line.strip() == _ACTIVE_HEADING:
            in_table = True
            continue
        if in_table and line.startswith("## "):
            break
        if not in_table or not line.lstrip().startswith("|"):
            continue
        cell = line.strip().strip("|").split("|")[0].strip().strip("`").strip()
        if not cell or cell == "Directory" or set(cell) <= {"-", ":"}:
            continue
        (valid if is_valid_project_name(cell) else invalid).append(cell)
    return valid, invalid
