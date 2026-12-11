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
        self.assertEqual(self.level("Modify", "Custom::ApiGatewayTimeout", "Conditional"), "noise")

    def test_listed_type_with_replacement_true_stays_red(self):
        self.assertEqual(self.level("Modify", "AWS::Lambda::Permission", "True"), "red")
        self.assertEqual(self.level("Modify", "Custom::ParamStorePopulate", "True"), "red")
        self.assertEqual(self.level("Modify", "Custom::ApiGatewayTimeout", "True"), "red")

    def test_remove_is_never_demoted(self):
        self.assertEqual(self.level("Remove", "AWS::Lambda::Permission"), "red")
        self.assertEqual(self.level("Remove", "Custom::ParamStorePopulate"), "red")
        self.assertEqual(self.level("Remove", "Custom::ApiGatewayTimeout"), "red")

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
        # A custom resource nobody has looked at yet is red until it is added to the list on purpose.
        self.assertEqual(self.level("Modify", "Custom::SomethingNew", "Conditional"), "red")

    def test_layer_versions_are_expected_to_be_replaced(self):
        for replacement in ("True", "Conditional"):
            self.assertEqual(self.level("Modify", "AWS::Lambda::LayerVersion", replacement), "expected")

    def test_expected_replacements_cover_only_a_modify_of_the_listed_type(self):
        self.assertEqual(self.level("Remove", "AWS::Lambda::LayerVersion"), "red")
        self.assertIsNone(self.level("Modify", "AWS::Lambda::LayerVersion", "False"))
        self.assertIsNone(self.level("Add", "AWS::Lambda::LayerVersion"))
        for resource_type in ("AWS::DynamoDB::Table", "AWS::S3::Bucket", "AWS::Lambda::Function", "AWS::IAM::Role"):
            self.assertEqual(self.level("Modify", resource_type, "True"), "red", resource_type)

    def test_nothing_that_holds_data_is_an_expected_replacement(self):
        self.assertEqual(list(RULES["expected"]), ["AWS::Lambda::LayerVersion"])
        self.assertFalse(set(RULES["expected"]) & set(RULES["stateful"]))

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


def executed(result, status="complete", detail=""):
    result["execution"] = {"status": status, "detail": detail}
    return result


def analyzed(name, service="x", **kwargs):
    return ac.analyze(sample(name), service, RULES, **kwargs)


class Decision(unittest.TestCase):
    """Execute automatically, or hold for a person."""

    def test_only_ignored_removal_executes(self):
        self.assertEqual(analyzed("normal.json")["decision"], "execute")

    def test_stateless_removals_execute_and_are_still_listed(self):
        result = analyzed("stateless-remove.json")
        self.assertEqual(result["decision"], "execute")
        self.assertEqual(red_ids(result), {"LegacySyncLambdaFunction", "LegacyPolicy"})
        self.assertEqual(result["data_risk"], [])

    def test_in_place_modify_of_tables_and_buckets_executes(self):
        result = analyzed("stateful-modify-in-place.json")
        self.assertEqual(result["decision"], "execute")
        self.assertEqual(result["destructive"], [])

    def test_removing_a_table_is_held_but_the_lambda_removal_is_not_the_reason(self):
        result = analyzed("remove.json")
        self.assertEqual(result["decision"], "manual")
        self.assertEqual([row["logical_id"] for row in result["data_risk"]], ["AdminConfigurationsTable"])
        self.assertEqual(len(result["destructive"]), 2)

    def test_true_and_conditional_replacements_of_data_are_held(self):
        result = analyzed("replacement.json")
        self.assertEqual(result["decision"], "manual")
        self.assertEqual(
            {row["logical_id"] for row in result["data_risk"]},
            {"AdminConfigurationsTable", "AdminUploadsBucket"},
        )

    def test_every_data_store_in_the_mixed_sample_is_held(self):
        result = analyzed("stateful-conditional.json")
        self.assertEqual(result["decision"], "manual")
        self.assertEqual(
            {row["logical_id"] for row in result["data_risk"]},
            {"RagPostgresDbCluster", "DocumentIndexQueue", "AdminSecret", "AlertsTopic"},
        )

    def test_unknown_resource_type_is_held(self):
        self.assertEqual(analyzed("unknown-type-remove.json")["decision"], "manual")

    def test_without_a_stateful_list_every_red_change_is_held(self):
        rules = dict(RULES, stateful=None)
        self.assertEqual(ac.analyze(sample("stateless-remove.json"), "x", rules)["decision"], "manual")

    def test_no_changes_and_failure_have_nothing_to_execute(self):
        self.assertEqual(analyzed("no-change.json")["decision"], "none")
        self.assertEqual(analyzed("failed.json")["decision"], "none")


class LayerReplaceRun(unittest.TestCase):
    """The run from the console screenshots: replaced layers, a noisy custom resource, a removed deployment.

    None of it holds data, so it must not hold the change set back.
    """

    def setUp(self):
        self.result = analyzed("lambda-layer-replace.json", "amplify-lambda", auto_execute=True)

    def test_it_executes_automatically(self):
        self.assertEqual(self.result["decision"], "execute")
        self.assertEqual(self.result["data_risk"], [])

    def test_each_screenshot_row_lands_where_expected(self):
        self.assertEqual(self.result["destructive"], [])
        self.assertEqual(
            {row["logical_id"] for row in self.result["expected"]},
            {"MarkitdownLambdaLayer", "PythonRequirementsLambdaLayer"},
        )
        self.assertEqual([row["logical_id"] for row in self.result["demoted"]], ["ParamStoreAutoPopulate"])
        self.assertEqual(
            [row["logical_id"] for row in self.result["ignored_destructive"]], ["ApiGatewayDeployment1796250253793"]
        )

    def test_summary_says_nothing_holds_data(self):
        text = ac.render_summary(self.result)
        self.assertIn("[!NOTE]", text)
        self.assertNotIn("[!CAUTION]", text)
        self.assertIn("executed automatically", text)

    def test_there_is_no_caution_block_for_it_even_with_auto_execute_off(self):
        text = ac.render_summary(analyzed("lambda-layer-replace.json"))
        self.assertNotIn("[!CAUTION]", text)
        self.assertIn("2 x AWS::Lambda::LayerVersion", text)
        self.assertIn("`expected_replacements`", text)
        self.assertIn("This run did not execute the change set", text)

    def test_the_overview_counts_them_as_known_noise(self):
        results = {"amplify-lambda": analyzed("lambda-layer-replace.json", "amplify-lambda")}
        text = ac.render_overview(["amplify-lambda"], results)
        self.assertNotIn("[!CAUTION]", text)
        self.assertRegex(text, r"\| 1 \| `amplify-lambda` \|.*\| 0 \| 3 \|")


class AutoExecuteWording(unittest.TestCase):
    def test_held_change_set_says_so_when_auto_execute_is_on(self):
        text = ac.render_summary(analyzed("remove.json", auto_execute=True))
        self.assertIn("HELD FOR MANUAL REVIEW", text)
        self.assertIn("`AdminConfigurationsTable` (AWS::DynamoDB::Table): Remove **(can hold data)**", text)
        self.assertIn("Re-run failed jobs", text)

    def test_test_change_sets_are_never_auto_executed(self):
        result = analyzed("normal.json", auto_execute=True, source_ref="refs/heads/x", is_test=True)
        self.assertFalse(result["auto_execute"])
        self.assertNotIn("executed automatically", ac.render_summary(result))


class StatefulConfig(unittest.TestCase):
    def test_shipped_config_lists_the_data_stores(self):
        for resource_type in ("AWS::DynamoDB::Table", "AWS::S3::Bucket", "AWS::RDS::DBInstance", "AWS::RDS::DBCluster"):
            self.assertIn(resource_type, RULES["stateful"])

    def test_nothing_that_is_ignored_or_noise_is_also_stateful(self):
        self.assertFalse((set(RULES["ignored_removals"]) | set(RULES["noise"])) & set(RULES["stateful"]))

    def test_lambda_layers_and_functions_are_not_stateful(self):
        for resource_type in ("AWS::Lambda::LayerVersion", "AWS::Lambda::Function", "AWS::IAM::ManagedPolicy"):
            self.assertNotIn(resource_type, RULES["stateful"])

    def test_wildcards_are_rejected_in_the_stateful_list(self):
        with self.assertRaises(ValueError):
            ConfigValidation.load(self, {"stateful_resource_types": ["AWS::DynamoDB::*"]})

    def test_missing_list_fails_closed(self):
        self.assertIsNone(ConfigValidation.load(self, {})["stateful"])


class OverviewOutcomes(unittest.TestCase):
    def overview(self, order, results):
        return ac.render_overview(order, results)

    def test_all_executed(self):
        results = {
            "a": executed(analyzed("normal.json", "a", auto_execute=True)),
            "b": executed(analyzed("stateless-remove.json", "b", auto_execute=True)),
        }
        text = self.overview(["a", "b"], results)
        self.assertIn("All change sets with changes were executed automatically", text)
        self.assertNotIn("[!CAUTION]", text)
        self.assertIn("[!NOTE]", text)
        self.assertIn("`LegacyPolicy` (AWS::IAM::ManagedPolicy): Remove", text)

    def test_held_service_blocks_the_ones_after_it(self):
        results = {
            "a": executed(analyzed("normal.json", "a", auto_execute=True)),
            "b": analyzed("remove.json", "b", auto_execute=True),
        }
        text = self.overview(["a", "b", "c", "d"], results)
        self.assertIn("Executed automatically", text)
        self.assertIn("**Held for manual review**", text)
        self.assertIn("| | `c` | | Not created (blocked by `b`)", text)
        self.assertIn("| | `d` | | Not created (blocked by `b`)", text)
        self.assertIn("Re-run failed jobs", text)
        self.assertIn("**(can hold data)**", text)

    def test_failed_execution_blocks_the_rest(self):
        results = {"a": executed(analyzed("normal.json", "a", auto_execute=True), "failed", "UPDATE_ROLLBACK_COMPLETE")}
        text = self.overview(["a", "b"], results)
        self.assertIn("Execution failed: UPDATE\\_ROLLBACK\\_COMPLETE", text)
        self.assertIn("Not created (blocked by `a`)", text)

    def test_auto_execute_off_looks_like_before(self):
        results = {"a": analyzed("remove.json", "a")}
        text = self.overview(["a", "b"], results)
        self.assertIn("This run did not execute any change set", text)
        self.assertIn("| | `b` | | Not created (job failed or did not run)", text)
        self.assertNotIn("Held for manual review", text)


class MarkExecuted(unittest.TestCase):
    def call(self, argv):
        return CommandLine.call(self, argv)

    def prepare(self, tmp):
        result_path = os.path.join(tmp, "x.result.json")
        self.call([
            "analyze", "--changeset", os.path.join(SAMPLES, "normal.json"), "--service", "x",
            "--auto-execute", "on", "--result-out", result_path,
        ])
        return result_path

    def test_analyze_records_the_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(self.prepare(tmp)) as handle:
                result = json.load(handle)
        self.assertEqual((result["decision"], result["auto_execute"], result["execution"]), ("execute", True, None))

    def test_records_status_and_appends_a_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_path = self.prepare(tmp)
            summary_path = os.path.join(tmp, "summary.md")
            code, _, _ = self.call([
                "mark-executed", "--result", result_path, "--status", "complete", "--summary-out", summary_path,
            ])
            self.assertEqual(code, 0)
            with open(result_path) as handle:
                self.assertEqual(json.load(handle)["execution"]["status"], "complete")
            with open(summary_path) as handle:
                self.assertIn("**Executed**", handle.read())

    def test_failure_is_shown_as_a_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_path = self.prepare(tmp)
            summary_path = os.path.join(tmp, "summary.md")
            self.call([
                "mark-executed", "--result", result_path, "--status", "failed",
                "--detail", "UPDATE_ROLLBACK_COMPLETE", "--summary-out", summary_path,
            ])
            with open(summary_path) as handle:
                text = handle.read()
            self.assertIn("[!WARNING]", text)
            self.assertIn("ROLLBACK", text)


class ExecutionVerdict(unittest.TestCase):
    """CloudFormation removes a change set after executing it, so the stack decides."""

    def verdict(self, stack, change_set, before="2026-12-11T20:00:00", after="2026-12-11T20:55:18"):
        return ac.execution_verdict(stack, change_set, before, after)

    def test_executed_change_set_that_is_already_gone_is_a_success(self):
        ok, detail = self.verdict("UPDATE_COMPLETE", "NOT_FOUND")
        self.assertTrue(ok, detail)

    def test_change_set_still_reported_complete_is_a_success(self):
        self.assertTrue(self.verdict("UPDATE_COMPLETE", "EXECUTE_COMPLETE")[0])

    def test_first_update_of_a_stack_with_no_previous_update_time(self):
        self.assertTrue(self.verdict("UPDATE_COMPLETE", "NOT_FOUND", before="None", after="2026-12-11T20:55:18")[0])

    def test_gone_change_set_with_an_unchanged_update_time_is_not_proof(self):
        ok, detail = self.verdict("UPDATE_COMPLETE", "NOT_FOUND", before="2026-12-11T20:55:18", after="2026-12-11T20:55:18")
        self.assertFalse(ok)
        self.assertIn("did not change", detail)

    def test_missing_update_time_after_is_not_proof(self):
        self.assertFalse(self.verdict("UPDATE_COMPLETE", "NOT_FOUND", after="")[0])

    def test_rollback_is_a_failure_even_when_the_change_set_is_gone(self):
        ok, detail = self.verdict("UPDATE_ROLLBACK_COMPLETE", "NOT_FOUND")
        self.assertFalse(ok)
        self.assertIn("UPDATE_ROLLBACK_COMPLETE", detail)

    def test_unreadable_change_set_state_is_a_failure(self):
        self.assertFalse(self.verdict("UPDATE_COMPLETE", "UNKNOWN")[0])
        self.assertFalse(self.verdict("UPDATE_COMPLETE", "EXECUTE_FAILED")[0])
        self.assertFalse(self.verdict("UPDATE_COMPLETE", "AVAILABLE")[0])

    def test_empty_stack_status_is_a_failure(self):
        self.assertFalse(self.verdict("", "NOT_FOUND")[0])

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ac.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_cli_exit_codes_and_message(self):
        base = ["execution-verdict", "--stack-status", "UPDATE_COMPLETE", "--change-set", "NOT_FOUND",
                "--updated-before", "a"]
        code, out, _ = self.call(base + ["--updated-after", "b"])
        self.assertEqual(code, 0)
        self.assertIn("stack updated", out)
        code, out, _ = self.call(base + ["--updated-after", "a"])
        self.assertEqual(code, 1)
        self.assertIn("did not change", out)


if __name__ == "__main__":
    unittest.main()
