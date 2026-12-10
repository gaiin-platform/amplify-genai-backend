"""Offline tests for var-file masking. All values here are made up.

    python3 -m unittest discover -s .github/scripts/tests -v
"""

import contextlib
import io
import os
import sys
import tempfile
import unittest

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(os.path.dirname(SCRIPTS_DIR))
sys.path.insert(0, SCRIPTS_DIR)

import mask_var_file as mv  # noqa: E402

PUBLIC = {"DEP_NAME", "DEP_REGION", "IDP_PREFIX", "LOG_LEVEL"}

VAR_FILE = """\
# comment line
DEP_NAME: "longdeploymentname"
DEP_REGION: "us-east-1"
IDP_PREFIX: "AmplifyGenAI"
LOG_LEVEL: "INFO"
AWS_ACCOUNT_ID: "123456789012"
CHANGE_SET_BOOLEAN: true
MIN_ACU: "0.5"
SHORT: "abc"
EMPTY: ""
OTHER_REGION: us-west-2
COGNITO_CLIENT_ID: "4h7example9clientid" #cognito_client_id from IAC output
SECRETS_ARN_NAME: arn:aws:secretsmanager:us-east-1:123456789012:secret:demo-app-secrets # trailing
SINGLE_QUOTED: 'value # with hash inside'
ADMINS: "first.admin@example.edu,second.admin@example.edu"
PERCENT: "50%off-coupon-code"
PRIVATE_KEY: |
  -----BEGIN FAKE KEY-----
  bGluZS1vbmUtb2YtdGhlLWZha2Uta2V5
  -----END FAKE KEY-----
SUBNETS:
  - subnet-0aaa1111bbbb2222c
  - "subnet-0ddd3333eeee4444f"
"""


def masks(text=VAR_FILE, public=PUBLIC):
    return mv.values_to_mask(text, public)[0]


class WhatIsMasked(unittest.TestCase):
    def test_secret_looking_values_are_masked_without_quotes_or_comments(self):
        result = masks()
        self.assertIn("4h7example9clientid", result)
        self.assertIn("arn:aws:secretsmanager:us-east-1:123456789012:secret:demo-app-secrets", result)
        self.assertIn("value # with hash inside", result)

    def test_multi_line_values_are_masked_line_by_line(self):
        result = masks()
        self.assertIn("-----BEGIN FAKE KEY-----", result)
        self.assertIn("bGluZS1vbmUtb2YtdGhlLWZha2Uta2V5", result)
        self.assertIn("-----END FAKE KEY-----", result)

    def test_list_items_are_masked(self):
        result = masks()
        self.assertIn("subnet-0aaa1111bbbb2222c", result)
        self.assertIn("subnet-0ddd3333eeee4444f", result)

    def test_comma_separated_values_are_masked_whole_and_per_item(self):
        result = masks()
        self.assertIn("first.admin@example.edu,second.admin@example.edu", result)
        self.assertIn("first.admin@example.edu", result)
        self.assertIn("second.admin@example.edu", result)

    def test_no_value_is_registered_twice(self):
        result = masks(VAR_FILE + 'COPY: "4h7example9clientid"\n')
        self.assertEqual(result.count("4h7example9clientid"), 1)


class WhatIsNotMasked(unittest.TestCase):
    def test_public_keys(self):
        result = masks()
        for value in ("longdeploymentname", "us-east-1", "AmplifyGenAI", "INFO"):
            self.assertNotIn(value, result)

    def test_short_boolean_numeric_and_empty_values(self):
        result = masks()
        for value in ("abc", "true", "0.5", "123456789012", ""):
            self.assertNotIn(value, result)

    def test_region_names_even_under_other_keys(self):
        self.assertNotIn("us-west-2", masks())

    def test_should_mask_rules(self):
        self.assertFalse(mv.should_mask("short"))
        self.assertFalse(mv.should_mask("12345678901234"))
        self.assertFalse(mv.should_mask("eu-central-1"))
        self.assertTrue(mv.should_mask("vpc-0123456789abcdef0"))


class Output(unittest.TestCase):
    def run_main(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as handle:
            handle.write(text)
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = mv.main([handle.name])
        finally:
            os.unlink(handle.name)
        return code, out.getvalue(), err.getvalue()

    def test_stdout_has_only_mask_commands(self):
        code, out, _ = self.run_main(VAR_FILE)
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertTrue(lines)
        self.assertTrue(all(line.startswith("::add-mask::") for line in lines))

    def test_percent_is_escaped_for_the_runner(self):
        _, out, _ = self.run_main(VAR_FILE)
        self.assertIn("::add-mask::50%25off-coupon-code", out)

    def test_stderr_reports_counts_and_never_a_value(self):
        _, out, err = self.run_main(VAR_FILE)
        self.assertIn("registered", err)
        for line in out.splitlines():
            value = line[len("::add-mask::"):]
            self.assertNotIn(value, err)

    def test_uses_the_public_keys_from_the_real_config(self):
        # DEP_NAME is public in deploy-config.json, so a long DEP_NAME stays readable in logs.
        _, out, _ = self.run_main(VAR_FILE)
        self.assertNotIn("longdeploymentname", out)


class ExampleFile(unittest.TestCase):
    def test_the_repo_example_var_file_parses(self):
        path = os.path.join(REPO_ROOT, "dev-var.yml-example")
        if not os.path.isfile(path):
            self.skipTest("dev-var.yml-example not present")
        with open(path, encoding="utf-8") as handle:
            pairs = mv.read_values(handle.read())
        keys = {key for key, _ in pairs}
        self.assertIn("DEP_REGION", keys)
        self.assertIn("IDP_PREFIX", keys)


if __name__ == "__main__":
    unittest.main()
