"""Offline tests for the change set analysis. Run from the repo root:

    python3 -m unittest discover -s .github/scripts/tests -v

The files in samples/ are hand-written examples in the shape returned by
`aws cloudformation describe-change-set`. They use a fake account ID and stack.
conditional-noise.json mirrors the first real run on amplify-lambda-admin.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.join(TESTS_DIR, "samples")
sys.path.insert(0, os.path.dirname(TESTS_DIR))

import analyze_changeset as ac  # noqa: E402

RULES = ac.load_rules()


def sample(name):
    with open(os.path.join(SAMPLES, name), encoding="utf-8") as handle:
        return json.load(handle)


def run(name, **kwargs):
    return ac.analyze(sample(name), "amplify-lambda-admin", RULES, **kwargs)


def red_ids(result):
    return {row["logical_id"] for row in result["destructive"]}


class Rules(unittest.TestCase):
    """Red is the default. Only an exact type with Modify + Conditional is demoted."""

    def level(self, action, resource_type, replacement=None):
        change = {"Action": action, "ResourceType": resource_type}
        if replacement:
            change["Replacement"] = replacement
        return ac.classify(change, RULES)

    def test_listed_type_with_conditional_is_demoted(self):
        self.assertEqual(self.level("Modify", "AWS::Lambda::Permission", "Conditional"), "noise")
        self.assertEqual(self.level("Modify", "Custom::ParamStorePopulate", "Conditional"), "noise")

    def test_listed_type_with_replacement_true_stays_red(self):
        self.assertEqual(self.level("Modify", "AWS::Lambda::Permission", "True"), "red")
        self.assertEqual(self.level("Modify", "Custom::ParamStorePopulate", "True"), "red")

    def test_remove_is_never_demoted(self):
        self.assertEqual(self.level("Remove", "AWS::Lambda::Permission"), "red")
        self.assertEqual(self.level("Remove", "Custom::ParamStorePopulate"), "red")

    def test_unlisted_types_stay_red_on_conditional(self):
        for resource_type in (
            "AWS::DynamoDB::Table",
            "AWS::S3::Bucket",
            "AWS::RDS::DBCluster",
            "AWS::RDS::DBInstance",
            "AWS::SQS::Queue",
            "AWS::SNS::Topic",
            "AWS::SecretsManager::Secret",
            "AWS::KMS::Key",
            "AWS::IAM::Role",
        ):
            self.assertEqual(self.level("Modify", resource_type, "Conditional"), "red", resource_type)

    def test_unlisted_custom_resource_stays_red(self):
        # Custom::ApiGatewayTimeout exists in the repo but is not on the list.
        self.assertEqual(self.level("Modify", "Custom::ApiGatewayTimeout", "Conditional"), "red")
        self.assertEqual(self.level("Modify", "Custom::SomethingNew", "Conditional"), "red")

    def test_in_place_changes_and_adds_are_not_destructive(self):
        self.assertIsNone(self.level("Modify", "AWS::DynamoDB::Table", "False"))
        self.assertIsNone(self.level("Add", "AWS::DynamoDB::Table"))

    def test_api_gateway_deployment_removal_is_the_only_ignored_removal(self):
        self.assertEqual(self.level("Remove", "AWS::ApiGateway::Deployment"), "ignored")
        self.assertEqual(list(RULES["ignored_removals"]), ["AWS::ApiGateway::Deployment"])
        # ...and only its removal. A replacement of it is still red.
        self.assertEqual(self.level("Modify", "AWS::ApiGateway::Deployment", "True"), "red")
        self.assertEqual(self.level("Modify", "AWS::ApiGateway::Deployment", "Conditional"), "red")

    def test_no_data_holding_type_is_on_the_noise_list(self):
        for resource_type in RULES["noise"]:
            self.assertTrue(
                resource_type == "AWS::Lambda::Permission" or resource_type.startswith("Custom::"),
                resource_type,
            )


class ConfigValidation(unittest.TestCase):
    def load(self, config):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump(config, handle)
        try:
            return ac.load_rules(handle.name)
        finally:
            os.unlink(handle.name)

    def test_wildcards_are_rejected(self):
        for bad in ("Custom::*", "*", "AWS::Lambda::*", "AWS::S3::Bucke?"):
            with self.assertRaises(ValueError, msg=bad):
                self.load({"conditional_replacement_noise": {bad: "x"}})
            with self.assertRaises(ValueError, msg=bad):
                self.load({"always_ignored_removals": {bad: "x"}})

    def test_names_that_are_not_resource_types_are_rejected(self):
        with self.assertRaises(ValueError):
            self.load({"conditional_replacement_noise": {"Custom": "x"}})

    def test_empty_lists_mean_everything_is_red(self):
        rules = self.load({})
        result = ac.analyze(sample("conditional-noise.json"), "x", rules)
        self.assertEqual(len(result["destructive"]), 18)  # 17 conditional + the API Gateway removal
        self.assertEqual(result["demoted"], [])


class RealRunNoise(unittest.TestCase):
    """The comment-only test run that reported 17 Replace (Conditional) entries."""

    def setUp(self):
        self.result = run("conditional-noise.json")

    def test_nothing_is_red(self):
        self.assertEqual(self.result["destructive"], [])

    def test_all_seventeen_are_demoted_and_counted(self):
        self.assertEqual(len(self.result["demoted"]), 17)
        text = ac.render_summary(self.result)
        self.assertNotIn("[!CAUTION]", text)
        self.assertIn("[!NOTE]", text)
        self.assertIn("15 x AWS::Lambda::Permission", text)
        self.assertIn("1 x Custom::ParamStorePopulate", text)
        self.assertIn("1 x Custom::AgentCoreWebSearch", text)

    def test_rows_are_still_listed_in_the_table(self):
        text = ac.render_summary(self.result)
        self.assertIn("`ParamStoreAutoPopulate`", text)
        self.assertIn("| Modify | Conditional |", text)


class StatefulStaysRed(unittest.TestCase):
    def setUp(self):
        self.result = run("stateful-conditional.json")

    def test_exactly_the_expected_rows_are_red(self):
        self.assertEqual(
            red_ids(self.result),
            {
                "RagPostgresDbCluster",  # RDS, Conditional
                "DocumentIndexQueue",  # SQS, Conditional
                "AdminSecret",  # Secrets Manager, True
                "AlertsTopic",  # SNS, Remove
                "GetUnderscoreadminUnderscoreconfigLambdaPermissionApiGateway",  # listed type, but True
                "OldUnderscoreendpointLambdaPermissionApiGateway",  # listed type, but Remove
                "ApiTimeoutSetting",  # custom resource that is not listed
            },
        )

    def test_only_the_conditional_permission_is_demoted(self):
        self.assertEqual(
            [row["logical_id"] for row in self.result["demoted"]],
            ["TestUnderscoreendpointLambdaPermissionApiGateway"],
        )

    def test_caution_comes_first_and_red_rows_lead_the_table(self):
        text = ac.render_summary(self.result)
        self.assertLess(text.index("[!CAUTION]"), text.index("| Action |"))
        self.assertIn("7 resource(s) will be DELETED or REPLACED", text)
        rows = [line for line in text.splitlines() if line.startswith("| ") and "Action" not in line]
        self.assertTrue(all("**" in row for row in rows[:7]))
        self.assertNotIn("**", rows[7])


class NoChange(unittest.TestCase):
    def test_empty_change_set_is_a_normal_outcome(self):
        result = run("no-change.json")
        self.assertEqual(result["outcome"], "no_changes")
        self.assertEqual(result["total_changes"], 0)
        self.assertEqual(result["destructive"], [])
        self.assertIn("No changes", ac.render_summary(result))

    def test_alternate_wording_from_cloudformation(self):
        doc = sample("no-change.json")
        doc["StatusReason"] = "No updates are to be performed."
        self.assertEqual(ac.analyze(doc, "x", RULES)["outcome"], "no_changes")


class Normal(unittest.TestCase):
    def setUp(self):
        self.result = run("normal.json")

    def test_counts(self):
        self.assertEqual(self.result["outcome"], "changes")
        self.assertEqual(self.result["counts"], {"Add": 3, "Modify": 3, "Remove": 1, "Other": 0})

    def test_nothing_is_flagged(self):
        self.assertEqual(self.result["destructive"], [])
        self.assertEqual(self.result["demoted"], [])

    def test_api_gateway_removal_is_ignored_but_reported(self):
        ignored = self.result["ignored_destructive"]
        self.assertEqual([row["resource_type"] for row in ignored], ["AWS::ApiGateway::Deployment"])
        self.assertIn("Not flagged", ac.render_summary(self.result))

    def test_summary_has_table_name_and_link(self):
        text = ac.render_summary(self.result)
        self.assertIn("| Action | Replacement | Resource type | Logical ID |", text)
        self.assertIn("`gha-1002-1-bbbbbbb`", text)
        self.assertIn("https://us-east-1.console.aws.amazon.com/cloudformation/home", text)
        self.assertNotIn("[!CAUTION]", text)

    def test_wording_does_not_claim_nothing_ran(self):
        text = ac.render_summary(self.result)
        self.assertIn("This run did not execute the change set", text)
        self.assertNotIn("Nothing has been executed", text)


class RemoveAndReplace(unittest.TestCase):
    def test_removals_are_red(self):
        result = run("remove.json")
        self.assertEqual(red_ids(result), {"AdminConfigurationsTable", "LegacySyncLambdaFunction"})

    def test_true_and_conditional_replacements_of_data_are_red(self):
        result = run("replacement.json")
        self.assertEqual(red_ids(result), {"AdminConfigurationsTable", "AdminUploadsBucket"})
        text = ac.render_summary(result)
        self.assertIn("`AdminConfigurationsTable` (AWS::DynamoDB::Table): Replace (True)", text)
        self.assertIn("`AdminUploadsBucket` (AWS::S3::Bucket): Replace (Conditional)", text)


class Failed(unittest.TestCase):
    def test_other_failures_are_errors(self):
        result = run("failed.json")
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("No export named", ac.render_summary(result))

    def test_unfinished_change_set_is_not_treated_as_ready(self):
        doc = sample("normal.json")
        doc["Status"] = "CREATE_IN_PROGRESS"
        self.assertEqual(ac.analyze(doc, "x", RULES)["outcome"], "failed")


class TestChangeSets(unittest.TestCase):
    """Change sets that were not built from dev."""

    def test_banner_is_first_and_names_the_ref(self):
        result = run("normal.json", source_ref="refs/heads/ci/some-branch", is_test=True)
        text = ac.render_summary(result)
        self.assertIn("TEST change set. Do not execute it.", text)
        self.assertIn("`refs/heads/ci/some-branch`", text)
        self.assertLess(text.index("TEST change set"), text.index("**Change set:**"))

    def test_dev_change_sets_have_no_banner(self):
        text = ac.render_summary(run("normal.json", source_ref="refs/heads/dev"))
        self.assertNotIn("TEST change set", text)

    def test_overview_shows_banner_and_does_not_invite_execution(self):
        results = {"embedding": ac.analyze(sample("normal.json"), "embedding", RULES, "refs/heads/x", True)}
        text = ac.render_overview(["embedding"], results)
        self.assertIn("TEST change set. Do not execute it.", text)
        self.assertIn("These are test change sets. Do not execute them.", text)
        self.assertNotIn("To deploy, open each link", text)


class StaleSelection(unittest.TestCase):
    NAMES = [
        "gha-100-1-aaaaaaa",
        "gha-200-1-bbbbbbb",
        "gha-test-300-1-ccccccc",
        "gha-test-400-1-ddddddd",
        "manual-fix-by-allen",
        "amplify-v6-admin-dev-1795449187372",
    ]

    def test_dev_run_deletes_only_older_dev_change_sets(self):
        self.assertEqual(ac.select_stale(self.NAMES, "gha-200-1-bbbbbbb", False), ["gha-100-1-aaaaaaa"])

    def test_test_run_deletes_only_older_test_change_sets(self):
        self.assertEqual(
            ac.select_stale(self.NAMES, "gha-test-400-1-ddddddd", True), ["gha-test-300-1-ccccccc"]
        )

    def test_test_run_never_touches_dev_change_sets(self):
        stale = ac.select_stale(self.NAMES, "gha-test-999-1-eeeeeee", True)
        self.assertFalse([name for name in stale if not name.startswith("gha-test-")])

    def test_dev_run_never_touches_test_change_sets(self):
        stale = ac.select_stale(self.NAMES, "gha-999-1-eeeeeee", False)
        self.assertFalse([name for name in stale if name.startswith("gha-test-")])

    def test_change_sets_made_by_people_are_never_selected(self):
        for is_test in (True, False):
            stale = ac.select_stale(self.NAMES, "none", is_test)
            self.assertNotIn("manual-fix-by-allen", stale)
            self.assertNotIn("amplify-v6-admin-dev-1795449187372", stale)


class CommitsSinceUpdate(unittest.TestCase):
    LOG = (
        "abc1234\t2026-11-28T10:00:00-06:00\tAllen Karns\tMerge pull request #430 from x/fix-admin\n"
        "def5678\t2026-11-25T09:30:00-06:00\tMax | Moundas\tfeat: add <b>thing</b> @someone #12\n"
    )

    def test_parse(self):
        commits = ac.parse_commits(self.LOG)
        self.assertEqual([c["sha"] for c in commits], ["abc1234", "def5678"])
        # shown in UTC, like the stack's last update time
        self.assertEqual(commits[0]["date"], "2026-11-28 16:00 UTC")
        self.assertEqual(commits[1]["date"], "2026-11-25 15:30 UTC")

    def test_unparseable_time_falls_back_to_the_date(self):
        self.assertEqual(ac.parse_commits("abc\t2026-11-28 garbage\tA\ts")[0]["date"], "2026-11-28")

    def test_section_lists_commits_and_escapes_markup(self):
        result = run(
            "normal.json", stack_updated="2026-11-20 14:03 UTC", commits=ac.parse_commits(self.LOG)
        )
        text = ac.render_summary(result)
        self.assertIn("Commits since this stack was last updated (2026-11-20 14:03 UTC)", text)
        self.assertIn("`abc1234` 2026-11-28 16:00 UTC Allen Karns: Merge pull request \\#430", text)
        self.assertIn("Max \\| Moundas", text)
        self.assertIn("\\<b\\>thing", text)
        self.assertIn("\\@someone", text)

    def test_long_lists_are_cut(self):
        commits = [{"sha": f"{i:07d}", "date": "2026-11-21", "author": "A", "subject": "s"} for i in range(35)]
        result = run("normal.json", stack_updated="2026-11-20", commits=commits)
        self.assertEqual(result["commits_since_update_total"], 35)
        self.assertEqual(len(result["commits_since_update"]), 20)
        self.assertIn("and 15 more", ac.render_summary(result))

    def test_no_commits_is_called_out(self):
        result = run("normal.json", stack_updated="2026-11-20", commits=[])
        self.assertIn("No commit touched this service", ac.render_summary(result))

    def test_section_is_absent_without_a_stack_time(self):
        self.assertNotIn("Commits since", ac.render_summary(run("normal.json")))


class ConsoleLink(unittest.TestCase):
    def test_link_is_url_encoded(self):
        url = run("normal.json")["console_url"]
        self.assertTrue(url.startswith("https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#"))
        self.assertIn("stackId=arn%3Aaws%3Acloudformation%3Aus-east-1%3A123456789012%3Astack%2F", url)

    def test_missing_ids_give_no_link(self):
        self.assertIsNone(ac.console_url(None, None))


class Overview(unittest.TestCase):
    def test_order_numbering_warning_and_noise_column(self):
        results = {
            "amplify-lambda": ac.analyze(sample("conditional-noise.json"), "amplify-lambda", RULES),
            "amplify-assistants": ac.analyze(sample("no-change.json"), "amplify-assistants", RULES),
            "amplify-lambda-admin": ac.analyze(sample("remove.json"), "amplify-lambda-admin", RULES),
        }
        order = ["amplify-lambda", "amplify-assistants", "amplify-lambda-admin", "embedding"]
        text = ac.render_overview(order, results)
        self.assertIn("[!CAUTION]", text)
        self.assertIn("2 resource(s) across 1 service(s)", text)
        self.assertRegex(text, r"\| 1 \| `amplify-lambda` \|.*\| 0 \| 17 \|")
        self.assertRegex(text, r"\| 2 \| `amplify-lambda-admin` \|.*\| \*\*2\*\* \| 0 \|")
        self.assertIn("| | `amplify-assistants` | `amplify-demo-admin-dev` | No changes |", text)
        self.assertIn("| | `embedding` | | Not created", text)
        self.assertIn("This run did not execute any change set", text)

    def test_noise_alone_raises_no_caution(self):
        results = {"embedding": ac.analyze(sample("conditional-noise.json"), "embedding", RULES)}
        self.assertNotIn("[!CAUTION]", ac.render_overview(["embedding"], results))


class CommandLine(unittest.TestCase):
    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ac.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_analyze_writes_result_and_appends_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_path = os.path.join(tmp, "admin.result.json")
            summary_path = os.path.join(tmp, "summary.md")
            commits_path = os.path.join(tmp, "commits.tsv")
            with open(summary_path, "w") as handle:
                handle.write("existing\n")
            with open(commits_path, "w") as handle:
                handle.write(CommitsSinceUpdate.LOG)
            code, _, _ = self.call([
                "analyze", "--changeset", os.path.join(SAMPLES, "remove.json"),
                "--service", "amplify-lambda-admin", "--test", "--source-ref", "refs/heads/x",
                "--stack-updated", "2026-11-20", "--commits-file", commits_path,
                "--result-out", result_path, "--summary-out", summary_path,
            ])
            self.assertEqual(code, 0)
            with open(result_path) as handle:
                result = json.load(handle)
            self.assertEqual(len(result["destructive"]), 2)
            self.assertTrue(result["is_test"])
            self.assertEqual(result["commits_since_update_total"], 2)
            with open(summary_path) as handle:
                text = handle.read()
            self.assertTrue(text.startswith("existing\n"))
            self.assertIn("[!CAUTION]", text)
            self.assertIn("TEST change set", text)

    def test_no_change_exits_zero_and_failure_exits_one(self):
        base = ["analyze", "--service", "x", "--changeset"]
        self.assertEqual(self.call(base + [os.path.join(SAMPLES, "no-change.json")])[0], 0)
        code, _, err = self.call(base + [os.path.join(SAMPLES, "failed.json")])
        self.assertEqual(code, 1)
        self.assertIn("No export named", err)

    def test_stale_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "list.json")
            with open(path, "w") as handle:
                json.dump({"Summaries": [{"ChangeSetName": n} for n in StaleSelection.NAMES]}, handle)
            code, out, _ = self.call(["stale", "--list", path, "--current", "gha-200-1-bbbbbbb"])
            self.assertEqual((code, out.split()), (0, ["gha-100-1-aaaaaaa"]))
            code, out, _ = self.call(["stale", "--list", path, "--current", "gha-test-400-1-ddddddd", "--test"])
            self.assertEqual(out.split(), ["gha-test-300-1-ccccccc"])

    def test_overview_reads_results_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.call([
                "analyze", "--changeset", os.path.join(SAMPLES, "normal.json"),
                "--service", "embedding", "--result-out", os.path.join(tmp, "embedding.result.json"),
            ])
            code, out, _ = self.call([
                "overview", "--results-dir", tmp, "--order", '["amplify-lambda","embedding"]',
            ])
            self.assertEqual(code, 0)
            self.assertIn("| 1 | `embedding` |", out)
            self.assertIn("`amplify-lambda` | | Not created", out)


if __name__ == "__main__":
    unittest.main()
