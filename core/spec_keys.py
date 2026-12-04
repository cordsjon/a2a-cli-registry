"""launch_spec keys an operator sets and no writer derives.

Dependency-free on purpose: 00_Governance's register_cli.py keeps its own copy
of this tuple, and its test_operator_spec_keys_match_the_registry loads this
file by path (core/populate.py imports sqlmodel, so it cannot be loaded from
outside the registry's venv). Writers that rebuild launch_spec copy every key
listed here from the stored spec into the new one; see docs/launch-spec.md.
"""

OPERATOR_SPEC_KEYS = ("smoke", "operator_run", "note")
