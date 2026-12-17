"""Runs the workflow's real "Execute change set" step against a stubbed `aws`.

GitHub runs `run:` steps with `bash -e`, and the step's own `set -uo pipefail` does not turn that
off. A command whose failure is an expected answer (for example describe-change-set failing with
ChangeSetNotFound after an execution) must therefore be guarded, or the step dies silently. Running
the step the way GitHub does is the only reliable check, so these tests do that.

    python3 -m unittest discover -s .github/scripts/tests -v
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(os.path.dirname(SCRIPTS_DIR))
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "deploy-dev.yml")
SAMPLE = os.path.join(SCRIPTS_DIR, "tests", "samples", "normal.json")

STUB_AWS = r"""#!/usr/bin/env bash
# Behaviour is chosen by $SCENARIO. State lives in $STATE.
args="$*"
case "$args" in
  *execute-change-set*) exit 0 ;;
  *"wait stack-update-complete"*) [ "$SCENARIO" = rollback ] && exit 255; exit 0 ;;
  *describe-stacks*LastUpdatedTime*)
    if [ -f "$STATE/lu" ]; then cat "$STATE/lu"; else echo "2026-12-11T20:00:00"; fi
    case "$SCENARIO" in ok_gone|ok_complete|rollback) echo "2026-12-11T20:55:18" > "$STATE/lu" ;; esac
    exit 0 ;;
  *describe-stacks*StackStatus*)
    [ "$SCENARIO" = rollback ] && echo UPDATE_ROLLBACK_COMPLETE || echo UPDATE_COMPLETE; exit 0 ;;
  *describe-change-set*)
    case "$SCENARIO" in
      ok_complete) echo EXECUTE_COMPLETE; exit 0 ;;
      denied) echo "An error occurred (AccessDenied) when calling the DescribeChangeSet operation: no" >&2; exit 254 ;;
      *) echo "An error occurred (ChangeSetNotFound) when calling the DescribeChangeSet operation: ChangeSet [x] does not exist" >&2; exit 254 ;;
    esac ;;
  *describe-stack-events*) echo "none"; exit 0 ;;
esac
exit 0
"""


def execute_step_script() -> str:
    """The `run:` text of the 'Execute change set' step, read without a YAML library."""
    with open(WORKFLOW, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    start = next(i for i, l in enumerate(lines) if l.strip() == "- name: Execute change set")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run + 1]) - len(lines[run + 1].lstrip())
    body = []
    for line in lines[run + 1:]:
        if line.strip() and (len(line) - len(line.lstrip())) < indent:
            break
        body.append(line[indent:] if line.strip() else "")
    return "\n".join(body) + "\n"


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class ExecuteStep(unittest.TestCase):
    def run_step(self, scenario: str):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "bin"))
            os.makedirs(os.path.join(tmp, "plan-out"))
            os.symlink(os.path.join(REPO_ROOT, ".github"), os.path.join(tmp, ".github"))
            stub = os.path.join(tmp, "bin", "aws")
            with open(stub, "w") as handle:
                handle.write(STUB_AWS)
            os.chmod(stub, 0o755)
            step = os.path.join(tmp, "step.sh")
            with open(step, "w") as handle:
                handle.write(execute_step_script())
            result = os.path.join(tmp, "plan-out", "chat-billing.result.json")
            subprocess.run(
                [sys.executable, os.path.join(SCRIPTS_DIR, "analyze_changeset.py"), "analyze",
                 "--changeset", SAMPLE, "--service", "chat-billing", "--auto-execute", "on",
                 "--result-out", result, "--summary-out", os.path.join(tmp, "ignored.md")],
                check=True, capture_output=True,
            )
            env = dict(os.environ, SCENARIO=scenario, STATE=tmp, SERVICE="chat-billing", CS="gha-1",
                       STACK="amplify-v6-chat-billing-dev", GITHUB_STEP_SUMMARY=os.path.join(tmp, "summary.md"),
                       PATH=os.path.join(tmp, "bin") + os.pathsep + os.environ["PATH"])
            # `-e` is what GitHub passes to `run:` steps (`bash -e {0}`).
            proc = subprocess.run(["bash", "-e", step], cwd=tmp, env=env, capture_output=True, text=True)
            with open(result) as handle:
                execution = json.load(handle).get("execution")
            return proc.returncode, proc.stdout + proc.stderr, execution

    def test_executed_change_set_that_is_gone_succeeds(self):
        code, out, execution = self.run_step("ok_gone")
        self.assertEqual(code, 0, out)
        self.assertEqual(execution["status"], "complete")

    def test_change_set_still_reported_complete_succeeds(self):
        code, out, execution = self.run_step("ok_complete")
        self.assertEqual(code, 0, out)
        self.assertEqual(execution["status"], "complete")

    def test_gone_change_set_with_unchanged_stack_is_reported_as_failed(self):
        code, out, execution = self.run_step("gone_unchanged")
        self.assertEqual(code, 1, out)
        self.assertIn("::error", out)
        self.assertEqual(execution["status"], "failed")

    def test_rollback_is_reported_as_failed_not_a_silent_exit(self):
        code, out, execution = self.run_step("rollback")
        self.assertEqual(code, 1, out)
        self.assertIn("UPDATE_ROLLBACK_COMPLETE", out)
        self.assertEqual(execution["status"], "failed")

    def test_unreadable_change_set_is_reported_as_failed_not_a_silent_exit(self):
        code, out, execution = self.run_step("denied")
        self.assertEqual(code, 1, out)
        self.assertIn("::error", out)
        self.assertEqual(execution["status"], "failed")


if __name__ == "__main__":
    unittest.main()
