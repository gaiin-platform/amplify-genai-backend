"""Static checks on deploy-dev.yml. Run from the repo root:

    python3 -m unittest discover -s .github/scripts/tests -v

The workflow runs pull requests with `pull_request_target`, where GITHUB_REF is `dev`.
A guard that still says "not a pull request" would then treat a pull request as a push to
`dev`, so these tests pin the properties that keep that from happening. They read the
workflow as text, so they need no extra packages.
"""

import os
import re
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "deploy-dev.yml")

DEPLOYS = "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')"

with open(WORKFLOW, encoding="utf-8") as f:
    TEXT = f.read()


def code_lines():
    return [(n, l) for n, l in enumerate(TEXT.splitlines(), 1) if not l.lstrip().startswith("#")]


def job_block(name):
    m = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)", TEXT, re.S | re.M)
    assert m, f"job {name} not found"
    return m.group(1)


def step_block(job, step_name):
    block = job_block(job)
    m = re.search(rf"^      - name: {re.escape(step_name)}\n(.*?)(?=^      - |\Z)", block, re.S | re.M)
    assert m, f"step {step_name!r} not found in job {job}"
    return m.group(1)


class Triggers(unittest.TestCase):
    def test_pull_requests_use_pull_request_target(self):
        self.assertRegex(TEXT, r"(?m)^  pull_request_target:\n")
        self.assertNotRegex(TEXT, r"(?m)^  pull_request:")

    def test_no_event_name_check_uses_plain_pull_request(self):
        for n, line in code_lines():
            self.assertNotRegex(line, r"event_name\s*[!=]=\s*'pull_request'", f"line {n}")
            self.assertNotRegex(line, r'\$EVENT"?\s*!?=\s*"pull_request"', f"line {n}")

    def test_no_guard_is_written_as_not_a_pull_request(self):
        # Negative guards fail open for any new event type, and for pull_request_target
        # (GITHUB_REF is dev). Deploy steps must name the events that may deploy.
        for n, line in code_lines():
            self.assertNotRegex(line, r"event_name\s*!=\s*'pull_request_target'.*&&\s*$", f"line {n}")
            self.assertNotRegex(line, r"if:\s*github\.event_name\s*!=", f"line {n}")


class DeploySteps(unittest.TestCase):
    def test_every_deploying_step_names_the_events_that_may_deploy(self):
        for step in (
            "Create change set",
            "Describe and analyze change set",
            "Execute change set",
            "Hold for manual review",
        ):
            block = step_block("plan", step)
            self.assertIn(DEPLOYS, block, step)

    def test_summary_job_runs_only_for_deploying_events(self):
        self.assertIn(DEPLOYS, job_block("summary"))

    def test_pull_request_validation_step_is_pull_request_only(self):
        block = step_block("plan", "Package (pull request validation)")
        self.assertIn("github.event_name == 'pull_request_target'", block)


class Environments(unittest.TestCase):
    def test_development_is_never_chosen_for_a_pull_request(self):
        m = re.search(r"environment:\s*>-\n(.*?)\n    permissions:", job_block("plan"), re.S)
        self.assertIsNotNone(m)
        expr = " ".join(m.group(1).split())
        self.assertRegex(expr, r"^\$\{\{ github\.event_name == 'pull_request_target' &&")
        self.assertIn("(needs.trust.outputs.trusted == 'true' && 'development-pr-admin' || 'development-pr')", expr)
        self.assertTrue(expr.endswith("|| 'development' }}"))

    def test_plan_waits_for_the_trust_job(self):
        self.assertRegex(job_block("plan"), r"needs: \[detect, trust\]")


class TrustJob(unittest.TestCase):
    def test_trust_job_never_checks_out_or_runs_pull_request_code(self):
        block = job_block("trust")
        self.assertNotIn("actions/checkout", block)
        self.assertNotIn("actions/cache", block)
        self.assertNotRegex(block, r"(?m)^\s+(secrets|id-token)")

    def test_trust_requires_author_and_pusher_to_be_admins_in_this_repo(self):
        block = job_block("trust")
        self.assertIn("github.event.pull_request.user.login", block)
        self.assertIn("github.actor", block)
        self.assertIn("github.event.pull_request.head.repo.full_name", block)
        self.assertIn('"$role" != "admin"', block)

    def test_trust_job_has_minimal_permissions(self):
        block = job_block("trust")
        self.assertIn("permissions:\n      contents: read", block)
        self.assertNotIn("write", block.split("steps:")[0])


class PullRequestCheckouts(unittest.TestCase):
    def test_jobs_that_run_pull_request_code_pin_the_head_sha_and_drop_credentials(self):
        for job in ("detect", "plan"):
            block = job_block(job)
            checkout = re.search(r"- uses: actions/checkout@v4\n        with:\n(.*?)(?=\n      - )", block, re.S)
            self.assertIsNotNone(checkout, job)
            self.assertIn("ref: ${{ github.event.pull_request.head.sha || github.sha }}", checkout.group(1), job)
            self.assertIn("persist-credentials: false", checkout.group(1), job)


if __name__ == "__main__":
    unittest.main()
