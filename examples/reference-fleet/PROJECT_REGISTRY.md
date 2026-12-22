# Example project registry

`autodiscover` scans the projects listed under `## Active Projects` and nothing
else. Parsing stops at the next `## ` heading, so a project moved to
`## Archived` stops being scanned — and its existing entries stay exactly as
they are rather than retiring, because a project the registry no longer lists
is reported `project_not_in_registry`, not treated as deleted.

Each row's first cell is a single directory name under `[autodiscover]
projects_root`. A cell with a separator, an absolute path or `..` is refused
before the scan takes any lock and is recorded as `invalid_project_name`.

## Active Projects

| Directory | Purpose | Status |
|-----------|---------|--------|
| `example-project` | the one CLI this example fleet ships | Active |

## Archived

| Directory | Purpose | Status |
|-----------|---------|--------|
| `example-archived` | never scanned: below the Active heading's table | Parked |
