"""A Lambda must define every environment variable its handler module reads when it is IMPORTED.

embedding.py reads os.environ["EMBEDDING_CHUNKS_INDEX_QUEUE"] at module level. A function that uses
that module but does not define the variable fails on every cold start with KeyError during import,
which API Gateway reports as 502 for every caller. terminate_embedding had no environment block.

This reads serverless.yml and the handler source; it needs no AWS access.
"""
import ast
from pathlib import Path

import yaml

SERVICE_DIR = Path(__file__).resolve().parents[1]


class _Loader(yaml.SafeLoader):
    """serverless.yml uses CloudFormation tags (!GetAtt, !ImportValue, ...); keep them as plain data."""


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def _import_time_env_reads(module_file: Path) -> set[str]:
    """Names read as os.environ["NAME"] by statements that run on import (not inside functions or classes)."""
    tree = ast.parse(module_file.read_text())
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for node in ast.walk(stmt):
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "environ"
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                names.add(node.slice.value)
    return names


def _functions_missing_import_time_env() -> list[str]:
    doc = yaml.load((SERVICE_DIR / "serverless.yml").read_text(), Loader=_Loader)
    provider_env = set((doc.get("provider", {}).get("environment") or {}).keys())
    problems = []
    for name, fn in (doc.get("functions") or {}).items():
        if not isinstance(fn, dict) or "handler" not in fn:
            continue
        module = fn["handler"].rsplit(".", 1)[0]
        module_file = SERVICE_DIR / f"{module}.py"
        if not module_file.exists():
            continue
        available = provider_env | set((fn.get("environment") or {}).keys())
        for var in sorted(_import_time_env_reads(module_file) - available):
            problems.append(f"{name} ({fn['handler']}): {var}")
    return problems


def test_every_function_defines_the_env_its_module_reads_on_import():
    problems = _functions_missing_import_time_env()
    assert not problems, (
        "These functions would fail with KeyError when their module is imported (502 for every caller):\n  "
        + "\n  ".join(problems)
    )


def test_the_check_itself_reads_import_time_names_only(tmp_path):
    """Guard against this test silently passing: it must see module-level reads and ignore reads inside functions."""
    src = tmp_path / "m.py"
    src.write_text(
        "import os\nA = os.environ['TOP_LEVEL']\n\ndef f():\n    return os.environ['INSIDE_FUNCTION']\n"
    )
    assert _import_time_env_reads(src) == {"TOP_LEVEL"}
