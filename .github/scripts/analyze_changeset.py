#!/usr/bin/env python3
"""Turn `aws cloudformation describe-change-set` JSON into a review summary.

Used by .github/workflows/deploy-dev.yml. It never calls AWS, so it can be run
and tested against saved JSON files (see tests/samples/):

    python3 .github/scripts/analyze_changeset.py analyze \
        --changeset .github/scripts/tests/samples/remove.json --service amplify-lambda-admin

Commands:
  analyze        One change set -> Markdown for the job summary plus a small result JSON.
  mark-executed  Record in that result JSON whether the change set was executed.
  execution-verdict  Decide from stack and change set state whether an execution succeeded.
  overview       All result JSON files of a run -> one table in execution order.
  stale          list-change-sets JSON -> names of older pipeline change sets to delete.

Warning levels. A resource change is "destructive" when
  * Action is "Remove", or
  * Action is "Modify" and Replacement is "True" or "Conditional"
    (a replacement deletes the resource and creates a new, empty one).

Every destructive change is RED unless one of three narrow rules in
deploy-config.json applies:
  * conditional_replacement_noise: resource types that report
    Replacement "Conditional" on every deploy. A change is demoted to a note
    only when its type is listed AND it is a Modify with Replacement
    "Conditional". A Remove or a Replacement "True" is never demoted.
  * always_ignored_removals: resource types whose Remove is expected on every
    deploy (AWS::ApiGateway::Deployment).
  * expected_replacements: resource types that are replaced by design whenever
    they change (AWS::Lambda::LayerVersion: a layer version is immutable, so a
    change publishes a new one). Only a Modify with Replacement "True" or
    "Conditional" is shown as a note. A Remove stays red.
All lists need exact type names. Wildcards are rejected.

Decision. On top of the warning levels, every analysis ends in one decision that the
workflow acts on:
  none     No changes, or the change set could not be created. Nothing to execute.
  execute  Changes exist and no RED change touches a data-bearing type. The workflow
           may execute the change set without a person.
  manual   A RED change touches a type under "stateful_resource_types" in
           deploy-config.json (tables, buckets, databases, ...), or a type that is
           unknown. A person reviews and executes it.
Red changes on any other type (a Lambda layer version, a Lambda, an IAM policy, ...)
are still listed, but they do not hold the change set back. Noise and ignored
changes never do. With no stateful list in the config, every red change holds it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from urllib.parse import quote

DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy-config.json")

NO_CHANGE_MARKERS = ("didn't contain changes", "no updates are to be performed")
PIPELINE_PREFIX = "gha-"
TEST_PREFIX = "gha-test-"
MAX_COMMITS_SHOWN = 20


def load_rules(config_path: str = DEFAULT_CONFIG) -> dict:
    """Read the two exception lists and refuse anything that is not an exact type name."""
    with open(config_path, encoding="utf-8") as handle:
        config = json.load(handle)
    stateful = config.get("stateful_resource_types") or None
    rules = {
        "noise": dict(config.get("conditional_replacement_noise", {})),
        "ignored_removals": dict(config.get("always_ignored_removals", {})),
        "expected": dict(config.get("expected_replacements", {})),
        # None (missing or empty) means "unknown": every red change holds the change set.
        "stateful": list(stateful) if stateful else None,
    }
    for name, types in rules.items():
        if types is None:
            continue
        for resource_type in types:
            if "*" in resource_type or "?" in resource_type or "::" not in resource_type:
                raise ValueError(
                    f"deploy-config.json: '{resource_type}' is not allowed in {name}. "
                    "Use exact resource type names, never wildcards."
                )
    return rules


def holds_data(resource_type: str, rules: dict) -> bool:
    """True when deleting or replacing this resource type can lose data.

    Fails closed: an unknown type, or a config without a stateful list, counts as data.
    """
    stateful = rules.get("stateful")
    if stateful is None or resource_type in ("", "Unknown"):
        return True
    return resource_type in stateful


def classify(change: dict, rules: dict) -> str | None:
    """Return 'red', 'noise', 'expected', 'ignored', or None when the change is not destructive."""
    action = change.get("Action")
    replacement = change.get("Replacement")
    resource_type = change.get("ResourceType", "")
    if action == "Remove":
        return "ignored" if resource_type in rules["ignored_removals"] else "red"
    if action == "Modify" and replacement in ("True", "Conditional") and resource_type in rules.get("expected", {}):
        return "expected"
    if action == "Modify" and replacement == "True":
        return "red"
    if action == "Modify" and replacement == "Conditional":
        return "noise" if resource_type in rules["noise"] else "red"
    return None


def console_url(stack_id: str | None, change_set_id: str | None) -> str | None:
    """Deep link to the change set in the AWS Console."""
    if not stack_id or not change_set_id:
        return None
    parts = change_set_id.split(":")
    if len(parts) < 6 or not parts[3]:
        return None
    region = parts[3]
    return (
        f"https://{region}.console.aws.amazon.com/cloudformation/home?region={region}"
        f"#/stacks/changesets/changes?stackId={quote(stack_id, safe='')}"
        f"&changeSetId={quote(change_set_id, safe='')}"
    )


def _utc(timestamp: str) -> str:
    """Show a commit time in UTC, the same zone as the stack's last update time."""
    try:
        moment = datetime.fromisoformat(timestamp.strip())
        if moment.tzinfo is None:
            return timestamp[:10]
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return timestamp[:10]


def parse_commits(text: str) -> list[dict]:
    """Parse `git log --format=%h%x09%cI%x09%an%x09%s` output."""
    commits = []
    for line in text.splitlines():
        parts = line.split("\t", 3)
        if len(parts) == 4 and parts[0]:
            commits.append({"sha": parts[0], "date": _utc(parts[1]), "author": parts[2], "subject": parts[3]})
    return commits


def analyze(
    changeset: dict,
    service: str,
    rules: dict,
    source_ref: str | None = None,
    is_test: bool = False,
    stack_updated: str | None = None,
    commits: list[dict] | None = None,
    auto_execute: bool = False,
) -> dict:
    """Reduce a describe-change-set response to what a reviewer needs.

    `auto_execute` says whether the workflow will execute eligible change sets. It only
    changes the wording and the result's `auto_execute` field. A test change set is
    never executed, whatever the caller says.
    """
    status = changeset.get("Status", "UNKNOWN")
    reason = changeset.get("StatusReason") or ""
    changes = [
        item["ResourceChange"]
        for item in changeset.get("Changes") or []
        if item.get("Type", "Resource") == "Resource" and "ResourceChange" in item
    ]

    if status == "CREATE_COMPLETE":
        outcome = "changes"
    elif status == "FAILED" and any(marker in reason.lower() for marker in NO_CHANGE_MARKERS):
        outcome = "no_changes"
        changes = []
    else:
        outcome = "failed"

    counts = {"Add": 0, "Modify": 0, "Remove": 0, "Other": 0}
    rows, destructive, demoted, ignored, data_risk, expected = [], [], [], [], [], []
    for change in changes:
        action = change.get("Action", "Unknown")
        counts[action if action in counts else "Other"] += 1
        level = classify(change, rules)
        row = {
            "action": action,
            "replacement": change.get("Replacement") or "-",
            "resource_type": change.get("ResourceType", "Unknown"),
            "logical_id": change.get("LogicalResourceId", "Unknown"),
            "level": level or "normal",
            "destructive": level == "red",
            "data_risk": False,
        }
        if level == "red":
            destructive.append(row)
            if holds_data(row["resource_type"], rules):
                row["data_risk"] = True
                data_risk.append(row)
        elif level == "noise":
            demoted.append(row)
        elif level == "expected":
            expected.append(row)
        elif level == "ignored":
            ignored.append(row)
        rows.append(row)

    if outcome == "changes":
        decision = "manual" if data_risk else "execute"
    else:
        decision = "none"

    commits = commits or []
    return {
        "service": service,
        "stack_name": changeset.get("StackName"),
        "stack_id": changeset.get("StackId"),
        "change_set_name": changeset.get("ChangeSetName"),
        "change_set_id": changeset.get("ChangeSetId"),
        "console_url": console_url(changeset.get("StackId"), changeset.get("ChangeSetId")),
        "aws_status": status,
        "aws_status_reason": reason,
        "outcome": outcome,
        "source_ref": source_ref,
        "is_test": bool(is_test),
        "counts": counts,
        "total_changes": len(rows),
        "destructive": destructive,
        "data_risk": data_risk,
        "demoted": demoted,
        "expected": expected,
        "ignored_destructive": ignored,
        "changes": rows,
        "stack_last_updated": stack_updated,
        "commits_since_update": commits[:MAX_COMMITS_SHOWN],
        "commits_since_update_total": len(commits),
        "decision": decision,
        "auto_execute": bool(auto_execute) and not is_test,
        # Filled in by `mark-executed`: {"status": "complete" | "failed", "detail": str}
        "execution": None,
    }


def _cell(value) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ")
    for char in ("\\", "|", "<", ">", "`", "*", "_", "[", "]", "@", "#"):
        text = text.replace(char, "\\" + char)
    return text


def _describe(row: dict) -> str:
    what = "Remove" if row["action"] == "Remove" else f"Replace ({row['replacement']})"
    return f"`{row['logical_id']}` ({row['resource_type']}): {what}"


def _type_counts(rows: list[dict]) -> list[str]:
    totals: dict[str, int] = {}
    for row in rows:
        totals[row["resource_type"]] = totals.get(row["resource_type"], 0) + 1
    return [f"{count} x {resource_type}" for resource_type, count in sorted(totals.items())]


def _test_banner(source_ref: str | None) -> list[str]:
    return [
        "> [!WARNING]",
        "> **TEST change set. Do not execute it.**",
        f"> It was built from `{source_ref or 'an unknown ref'}`, not from `dev`. "
        f"Its name starts with `{TEST_PREFIX}`.",
        "",
    ]


def render_summary(result: dict) -> str:
    """Markdown for one service, written to the GitHub job summary."""
    lines = [f"### `{result['service']}` → stack `{result['stack_name']}`", ""]
    if result.get("is_test"):
        lines += _test_banner(result.get("source_ref"))

    if result["outcome"] == "no_changes":
        lines += ["No changes. There is nothing to review or execute for this service.", ""]
        return "\n".join(lines)

    if result["outcome"] == "failed":
        lines += [
            "> [!WARNING]",
            f"> The change set could not be created (status `{result['aws_status']}`).",
            f"> Reason from CloudFormation: {result['aws_status_reason'] or 'none given'}",
            "",
        ]
        return "\n".join(lines)

    destructive = result["destructive"]
    auto = result.get("auto_execute", False)
    held = result.get("decision") == "manual"
    if destructive and (held or not auto):
        lines += [
            "> [!CAUTION]",
            f"> **{len(destructive)} resource(s) will be DELETED or REPLACED if this change set is executed.**",
            "> A replacement deletes the resource and creates a new, empty one. Check for data loss before executing.",
        ]
        if held and auto:
            lines.append(
                f"> **HELD FOR MANUAL REVIEW:** {len(result['data_risk'])} of them can hold data (marked below)."
            )
        lines += [
            f"> - {_describe(row)}" + (" **(can hold data)**" if row.get("data_risk") else "")
            for row in destructive
        ]
        lines.append("")
    elif destructive:
        lines += [
            "> [!NOTE]",
            f"> {len(destructive)} resource(s) will be deleted or replaced. None of them hold data, "
            "so this change set does not need manual review.",
        ]
        lines += [f"> - {_describe(row)}" for row in destructive]
        lines.append("")

    link = f"[Open in the AWS Console]({result['console_url']})" if result["console_url"] else "(no console link)"
    counts = result["counts"]
    count_text = f"Add {counts['Add']}, Modify {counts['Modify']}, Remove {counts['Remove']}"
    if counts["Other"]:
        count_text += f", Other {counts['Other']}"
    lines += [f"**Change set:** `{result['change_set_name']}`  {link}", "", f"**Changes:** {count_text}", ""]

    demoted = result.get("demoted") or []
    if demoted:
        lines += [
            "> [!NOTE]",
            f"> {len(demoted)} change(s) show Replace (Conditional) on resource types that report it on every deploy. "
            "They are not expected to be replaced. See `conditional_replacement_noise` in deploy-config.json.",
        ]
        lines += [f"> - {entry}" for entry in _type_counts(demoted)]
        lines.append("")

    expected = result.get("expected") or []
    if expected:
        lines += [
            "> [!NOTE]",
            f"> {len(expected)} resource(s) are replaced by a new one, which is normal for their type. "
            "The new one takes over in the same update and no data is lost. "
            "See `expected_replacements` in deploy-config.json.",
        ]
        lines += [f"> - {entry}" for entry in _type_counts(expected)]
        lines.append("")

    lines += ["| Action | Replacement | Resource type | Logical ID |", "|---|---|---|---|"]
    ordered = sorted(result["changes"], key=lambda row: not row["destructive"])
    for row in ordered:
        action = f"**{row['action']}**" if row["destructive"] else row["action"]
        lines.append(
            f"| {action} | {_cell(row['replacement'])} | {_cell(row['resource_type'])} | `{row['logical_id']}` |"
        )
    lines.append("")

    if result["ignored_destructive"]:
        types = sorted({row["resource_type"] for row in result["ignored_destructive"]})
        lines += [
            f"Not flagged (expected on every deploy, see `always_ignored_removals` in deploy-config.json): {', '.join(types)}",
            "",
        ]

    lines += _render_commits(result)
    if held and auto:
        lines += [
            "**Held for manual review. This run did not execute the change set.** Review it and execute it from "
            "the AWS Console, then use *Re-run failed jobs* on this workflow run to continue with the "
            "remaining services.",
            "",
        ]
    elif auto:
        lines += [
            "No resource that holds data is deleted or replaced. This change set is executed automatically "
            "in the next step.",
            "",
        ]
    else:
        lines += [
            "This run did not execute the change set. Review it, then execute it from the AWS Console.",
            "",
        ]
    return "\n".join(lines)


def _render_commits(result: dict) -> list[str]:
    """Commits that touched this service since its stack was last updated."""
    updated = result.get("stack_last_updated")
    if not updated:
        return []
    shown = result.get("commits_since_update") or []
    total = result.get("commits_since_update_total", len(shown))
    lines = [f"#### Commits since this stack was last updated ({_cell(updated)})", ""]
    if not shown:
        lines += [
            "No commit touched this service or the shared paths since then. "
            "If the table above still lists changes, check with the team before executing.",
            "",
        ]
        return lines
    lines += [
        "Executing this change set deploys all of these, not only the latest push:",
        "",
    ]
    lines += [f"- `{c['sha']}` {c['date']} {_cell(c['author'])}: {_cell(c['subject'])}" for c in shown]
    if total > len(shown):
        lines.append(f"- and {total - len(shown)} more")
    lines += [
        "",
        "The list uses the stack's last update time in CloudFormation, so a deploy from a laptop also resets it.",
        "",
    ]
    return lines


def _overview_status(result: dict | None) -> tuple[str, bool]:
    """(status text, stops the chain) for one service row. Empty text when nothing is automatic."""
    if result is None:
        return ("", False)
    if result["outcome"] != "changes" or not result.get("auto_execute"):
        return ("", False)
    execution = result.get("execution")
    if execution and execution.get("status") == "complete":
        return ("Executed automatically", False)
    if execution:
        return (f"Execution failed: {_cell(execution.get('detail', ''))}", True)
    if result.get("decision") == "manual":
        return ("**Held for manual review**", True)
    return ("Not executed (job stopped before execution)", True)


def render_overview(order: list[str], results: dict[str, dict]) -> str:
    """One table for the whole run, in the order the change sets should be executed."""
    lines = ["## Change sets created by this run", ""]
    tests = [results[name] for name in order if name in results and results[name].get("is_test")]
    if tests:
        lines += _test_banner(tests[0].get("source_ref"))

    def held(result: dict) -> bool:
        # With auto-execute off nothing is held back: every red row is shown, as before.
        return bool(result["destructive"]) and (result.get("decision") == "manual" or not result.get("auto_execute"))

    flagged = [results[name] for name in order if name in results and held(results[name])]
    if flagged:
        total = sum(len(result["destructive"]) for result in flagged)
        lines += [
            "> [!CAUTION]",
            f"> **{total} resource(s) across {len(flagged)} service(s) will be DELETED or REPLACED.**",
        ]
        for result in flagged:
            lines += [
                f"> - `{result['service']}`: {_describe(row)}" + (" **(can hold data)**" if row.get("data_risk") else "")
                for row in result["destructive"]
            ]
        lines.append("")

    auto_deletes = [
        results[name]
        for name in order
        if name in results
        and results[name]["destructive"]
        and not held(results[name])
        and (results[name].get("execution") or {}).get("status") == "complete"
    ]
    if auto_deletes:
        lines += ["> [!NOTE]", "> Executed automatically with deletes or replacements of resources that hold no data:"]
        for result in auto_deletes:
            lines += [f"> - `{result['service']}`: {_describe(row)}" for row in result["destructive"]]
        lines.append("")

    lines += [
        "| # | Service | Stack | Change set | Add | Modify | Remove | Deletes or replacements | Known noise | Status |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    step = 0
    pending = 0
    executed = 0
    held_count = 0
    blocker = None
    for name in order:
        result = results.get(name)
        status, blocks = _overview_status(result)
        if status.startswith("**Held"):
            held_count += 1
        if status == "Executed automatically":
            executed += 1
        if result is None:
            pending += 1
            why = f"blocked by `{blocker}`" if blocker else "job failed or did not run"
            lines.append(f"| | `{name}` | | Not created ({why}) | | | | | | |")
        elif result["outcome"] == "no_changes":
            lines.append(f"| | `{name}` | `{result['stack_name']}` | No changes | 0 | 0 | 0 | | | |")
        elif result["outcome"] == "failed":
            pending += 1
            lines.append(
                f"| | `{name}` | `{result['stack_name']}` | Failed: {_cell(result['aws_status_reason'])} | | | | | | |"
            )
        else:
            step += 1
            counts = result["counts"]
            name_cell = f"`{result['change_set_name']}`"
            if result["console_url"]:
                name_cell = f"[{name_cell}]({result['console_url']})"
            warn = f"**{len(result['destructive'])}**" if result["destructive"] else "0"
            lines.append(
                f"| {step} | `{name}` | `{result['stack_name']}` | {name_cell} | "
                f"{counts['Add']} | {counts['Modify']} | {counts['Remove']} | {warn} | {len(result.get('demoted') or []) + len(result.get('expected') or [])} "
                f"| {status} |"
            )
        if blocks and blocker is None:
            blocker = name
    lines.append("")

    if step and tests:
        lines += ["These are test change sets. Do not execute them.", ""]
    elif held_count:
        lines += [
            "**Held for manual review.** Open each held change set above, review it and choose "
            "*Execute change set* in the AWS Console. Then use *Re-run failed jobs* on this workflow run: "
            "the held services will report no changes and the services after them will run.",
            "",
        ]
    elif step and executed == step:
        lines += ["**All change sets with changes were executed automatically.**", ""]
    elif step:
        lines += [
            "**This run did not execute any change set.** To deploy, open each link, review the changes and choose "
            "*Execute change set*. Follow the numbered order, because later services depend on earlier ones.",
            "",
        ]
    else:
        lines += ["No change sets need to be executed.", ""]
    if pending:
        lines += [f"{pending} service(s) have no change set. See the failed job for details.", ""]
    return "\n".join(lines)


def execution_verdict(
    stack_status: str,
    change_set_state: str,
    updated_before: str = "",
    updated_after: str = "",
) -> tuple[bool, str]:
    """Did executing a change set work?

    CloudFormation removes a change set once it has been executed, so describing it afterwards
    normally fails with ChangeSetNotFound. The stack is the source of truth: it must be
    UPDATE_COMPLETE. The change set is then either still reported as EXECUTE_COMPLETE, or it is
    gone (change_set_state "NOT_FOUND"), and in that case the stack's last update time must have
    moved, which shows that this execution (and not an earlier one) produced the stack status.

    change_set_state is the change set's ExecutionStatus, "NOT_FOUND" when describe-change-set
    reported ChangeSetNotFound, or "UNKNOWN" for any other failure to read it.
    """
    if stack_status != "UPDATE_COMPLETE":
        return False, f"stack status {stack_status or 'UNKNOWN'}"
    if change_set_state == "EXECUTE_COMPLETE":
        return True, "stack updated"
    if change_set_state == "NOT_FOUND":
        if updated_after and updated_after != updated_before:
            return True, "stack updated (the executed change set is removed by CloudFormation)"
        return False, "change set is gone but the stack's last update time did not change"
    return False, f"change set status {change_set_state or 'UNKNOWN'}"


def select_stale(names: list[str], current: str, is_test: bool) -> list[str]:
    """Older pipeline change sets that this run may delete.

    Runs from dev only delete dev change sets, and test runs only delete test
    change sets, so a run from a feature branch can never remove the change
    set someone is about to execute. Change sets made by people are never
    selected.
    """
    stale = []
    for name in names:
        if name == current or not name.startswith(PIPELINE_PREFIX):
            continue
        if name.startswith(TEST_PREFIX) == bool(is_test):
            stale.append(name)
    return stale


def _write(path: str | None, text: str, append: bool = False) -> None:
    if not path or path == "-":
        sys.stdout.write(text)
        return
    with open(path, "a" if append else "w", encoding="utf-8") as handle:
        handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    one = commands.add_parser("analyze", help="analyze one describe-change-set JSON file")
    one.add_argument("--changeset", required=True, help="describe-change-set JSON file")
    one.add_argument("--service", required=True, help="service folder name")
    one.add_argument("--config", default=DEFAULT_CONFIG)
    one.add_argument("--source-ref", help="git ref the change set was built from")
    one.add_argument("--test", action="store_true", help="mark as a test change set (not built from dev)")
    one.add_argument("--stack-updated", help="when the stack was last updated (ISO time)")
    one.add_argument("--commits-file", help="git log output: sha, date, author, subject separated by tabs")
    one.add_argument("--summary-out", help="append Markdown here (default: stdout)")
    one.add_argument("--result-out", help="write the result JSON here")
    one.add_argument(
        "--auto-execute", choices=("on", "off"), default="off",
        help="whether the workflow will execute eligible change sets (changes the wording only)",
    )

    done = commands.add_parser("mark-executed", help="record the outcome of executing a change set")
    done.add_argument("--result", required=True, help="<service>.result.json written by analyze")
    done.add_argument("--status", required=True, choices=("complete", "failed"))
    done.add_argument("--detail", default="", help="short reason, shown in the overview")
    done.add_argument("--summary-out", help="append a line to this Markdown file (default: stdout)")

    verdict = commands.add_parser("execution-verdict", help="decide whether an execution succeeded")
    verdict.add_argument("--stack-status", required=True)
    verdict.add_argument("--change-set", required=True,
                         help="ExecutionStatus of the change set, NOT_FOUND, or UNKNOWN")
    verdict.add_argument("--updated-before", default="", help="stack LastUpdatedTime before executing")
    verdict.add_argument("--updated-after", default="", help="stack LastUpdatedTime after the wait")

    many = commands.add_parser("overview", help="summarize all results of a run")
    many.add_argument("--results-dir", required=True, help="folder with <service>.result.json files")
    many.add_argument("--order", required=True, help="JSON list of services in execution order")
    many.add_argument("--summary-out", help="append Markdown here (default: stdout)")

    old = commands.add_parser("stale", help="print older pipeline change sets that may be deleted")
    old.add_argument("--list", required=True, help="`aws cloudformation list-change-sets` JSON file")
    old.add_argument("--current", required=True, help="name of the change set this run created")
    old.add_argument("--test", action="store_true", help="this run is a test run (not from dev)")

    args = parser.parse_args(argv)

    if args.command == "analyze":
        with open(args.changeset, encoding="utf-8") as handle:
            changeset = json.load(handle)
        commits = []
        if args.commits_file and os.path.isfile(args.commits_file):
            with open(args.commits_file, encoding="utf-8", errors="replace") as handle:
                commits = parse_commits(handle.read())
        result = analyze(
            changeset,
            args.service,
            load_rules(args.config),
            source_ref=args.source_ref,
            is_test=args.test,
            stack_updated=args.stack_updated,
            commits=commits,
            auto_execute=args.auto_execute == "on",
        )
        if args.result_out:
            _write(args.result_out, json.dumps(result, indent=2) + "\n")
        _write(args.summary_out, render_summary(result) + "\n", append=True)
        if result["outcome"] == "failed":
            print(
                f"error: change set {result['change_set_name']} is {result['aws_status']}: "
                f"{result['aws_status_reason']}",
                file=sys.stderr,
            )
            return 1
        return 0

    if args.command == "execution-verdict":
        ok, detail = execution_verdict(args.stack_status, args.change_set, args.updated_before, args.updated_after)
        print(detail)
        return 0 if ok else 1

    if args.command == "mark-executed":
        with open(args.result, encoding="utf-8") as handle:
            result = json.load(handle)
        result["execution"] = {"status": args.status, "detail": args.detail}
        _write(args.result, json.dumps(result, indent=2) + "\n")
        name = f"`{result['change_set_name']}` on `{result['stack_name']}`"
        if args.status == "complete":
            text = f"**Executed** {name}. The stack update completed.\n"
        else:
            text = f"> [!WARNING]\n> Executing {name} failed: {_cell(args.detail) or 'see the job log'}\n"
        _write(args.summary_out, text + "\n", append=True)
        return 0

    if args.command == "stale":
        with open(args.list, encoding="utf-8") as handle:
            summaries = json.load(handle).get("Summaries") or []
        names = [item.get("ChangeSetName", "") for item in summaries]
        for name in select_stale(names, args.current, args.test):
            print(name)
        return 0

    order = json.loads(args.order)
    results = {}
    for name in order:
        path = os.path.join(args.results_dir, f"{name}.result.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                results[name] = json.load(handle)
    _write(args.summary_out, render_overview(order, results) + "\n", append=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
