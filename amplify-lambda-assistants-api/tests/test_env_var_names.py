"""Every environment variable a handler declares with @required_env_vars must actually be defined for it.

@required_env_vars resolves each name from the Lambda environment (then Parameter Store) and raises
EnvVarError if it is in neither. It runs BEFORE @validated, so a name that is declared but never defined
makes the route fail for every caller, authenticated or not, with a 502. get_job_result and
update_job_result declared JOBS_DYNAMODB_TABLE and S3_JOBS_BUCKET while serverless.yml defines
JOB_STATUS_TABLE and JOB_RESULTS_BUCKET.

This reads serverless.yml and the handler source; it needs no AWS access.
"""
import ast
from pathlib import Path

import yaml

SERVICE_DIR = Path(__file__).resolve().parents[1]

# Names that are intentionally resolved from Parameter Store rather than defined in serverless.yml.
FROM_PARAMETER_STORE: set[str] = set()


class _Loader(yaml.SafeLoader):
    """serverless.yml uses CloudFormation tags (!GetAtt, !ImportValue, ...); keep them as plain data."""


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def _defined_env_names() -> set[str]:
    doc = yaml.load((SERVICE_DIR / "serverless.yml").read_text(), Loader=_Loader)
    names = set((doc.get("provider", {}).get("environment") or {}).keys())
    for fn in (doc.get("functions") or {}).values():
        if isinstance(fn, dict):
            names |= set((fn.get("environment") or {}).keys())
    return names


def _declared_env_names(source_file: Path) -> list[tuple[str, str]]:
    """(function name, env var name) for every key of every @required_env_vars({...}) decorator."""
    tree = ast.parse(source_file.read_text())
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if (
                isinstance(deco, ast.Call)
                and getattr(deco.func, "id", getattr(deco.func, "attr", None)) == "required_env_vars"
                and deco.args
                and isinstance(deco.args[0], ast.Dict)
            ):
                for key in deco.args[0].keys:
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        found.append((node.name, key.value))
    return found


def test_every_required_env_var_is_defined_for_the_service():
    defined = _defined_env_names() | FROM_PARAMETER_STORE
    missing = [
        f"{fn}: {name}"
        for src in sorted((SERVICE_DIR / "service").glob("*.py"))
        for fn, name in _declared_env_names(src)
        if name not in defined
    ]
    assert not missing, (
        "These handlers require environment variables that serverless.yml never defines, so the route "
        "fails for every caller:\n  " + "\n  ".join(missing)
    )


def test_the_check_itself_notices_a_bad_name(tmp_path):
    """Guard against this test silently passing: it must flag an undefined name."""
    src = tmp_path / "h.py"
    src.write_text(
        "@required_env_vars({'NOT_DEFINED_ANYWHERE': [1]})\n@validated('x')\ndef handler(event, context): pass\n"
    )
    assert _declared_env_names(src) == [("handler", "NOT_DEFINED_ANYWHERE")]
    assert "NOT_DEFINED_ANYWHERE" not in _defined_env_names()
