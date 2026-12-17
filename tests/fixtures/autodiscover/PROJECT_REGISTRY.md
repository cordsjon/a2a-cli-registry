# Fixture project registry

## Numbering Convention

Mirrors the live `00_Governance/PROJECT_REGISTRY.md` shape: several tables,
only the `## Active Projects` one is read.

## Active Projects

| Directory | Purpose | Status |
|-----------|---------|--------|
| `fixture-a` | Two detectable CLIs | Active |
| `fixture-b` | One detectable CLI | Active |
| `00_Governance` | The project the post-commit hook names | Active |
| `../outside` | Invalid name; must be refused, not scanned | Active |

## Archived / Parked

| Directory | Purpose | Status |
|-----------|---------|--------|
| `fixture-unlisted` | Must never be scanned | Parked |
