#!/usr/bin/env bash
# Gives the dev pipeline role the permissions it needs to execute change sets.
#
#   ./docs/iam/apply-dev-pipeline-role.sh            # dry run: shows what would change, changes nothing
#   ./docs/iam/apply-dev-pipeline-role.sh --apply    # does it
#
# Run it as someone with IAM write access to the dev account (AWS CLI v2, jq).
# See "Setting up the role for automatic execution" in docs/deployment-pipeline.md.
#
# What --apply does, in order. Every step can be run again safely.
#   1. Creates (or updates) two managed policies from the JSON files next to this script.
#   2. Attaches both to the pipeline role.
#   3. Removes only cloudformation:ExecuteChangeSet from the role's explicit Deny.
#      UpdateStack and DeleteStack stay denied. The old policy is saved to a backup file.
#   4. Checks the result with the IAM policy simulator, which changes nothing.
#
# It does NOT turn automatic execution on. That is the last step, printed at the end.
set -euo pipefail

ROLE="${ROLE:-amplify-backend-dev-changesets}"
DEP_NAME="${DEP_NAME:-v6}"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
INLINE_POLICY="${INLINE_POLICY:-changeset-create-only}"
PREFIX="${POLICY_PREFIX:-amplify-backend-dev-pipeline-execute}"
APPLY=false
[ "${1:-}" = "--apply" ] && APPLY=true

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export AWS_PAGER=""
for tool in aws jq; do
  command -v "$tool" >/dev/null || { echo "Missing tool: $tool" >&2; exit 1; }
done

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
say() { printf '\n== %s\n' "$*"; }

echo "Account:  $ACCOUNT_ID"
echo "Region:   $REGION"
echo "Role:     $ROLE"
echo "Resources named: amplify-$DEP_NAME-*"
$APPLY && echo "Mode:     APPLY (changes will be made)" || echo "Mode:     DRY RUN (nothing will be changed)"

aws iam get-role --role-name "$ROLE" >/dev/null \
  || { echo "Role $ROLE not found in account $ACCOUNT_ID. Wrong account?" >&2; exit 1; }

# ---- 1. render the two policies -------------------------------------------------
say "1. Policies"
for kind in compute data; do
  src="$HERE/dev-pipeline-execute-$kind-policy.json"
  out="$WORK/$kind.json"
  sed -e "s/<ACCOUNT_ID>/$ACCOUNT_ID/g" -e "s/<REGION>/$REGION/g" -e "s/<DEP_NAME>/$DEP_NAME/g" "$src" > "$out"
  jq -e . "$out" >/dev/null
  if grep -q '<[A-Z_]*>' "$out"; then echo "Unreplaced placeholder in $src" >&2; exit 1; fi
  name="$PREFIX-$kind"
  arn="arn:aws:iam::$ACCOUNT_ID:policy/$name"
  size="$(tr -d ' \n\t' < "$out" | wc -c | tr -d ' ')"
  if aws iam get-policy --policy-arn "$arn" >/dev/null 2>&1; then
    current="$(aws iam get-policy-version --policy-arn "$arn" \
      --version-id "$(aws iam get-policy --policy-arn "$arn" --query Policy.DefaultVersionId --output text)" \
      --query PolicyVersion.Document --output json)"
    if [ "$(jq -S . <<<"$current")" = "$(jq -S . "$out")" ]; then
      echo "$name: exists and is already up to date ($size characters)"
      continue
    fi
    echo "$name: exists, will be updated with a new version ($size characters)"
    if $APPLY; then
      versions="$(aws iam list-policy-versions --policy-arn "$arn" --query 'Versions[?IsDefaultVersion==`false`]|sort_by(@,&CreateDate)[].VersionId' --output text)"
      count="$(wc -w <<<"$versions" | tr -d ' ')"
      if [ "$count" -ge 4 ]; then   # a policy can hold 5 versions
        aws iam delete-policy-version --policy-arn "$arn" --version-id "$(awk '{print $1}' <<<"$versions")"
      fi
      aws iam create-policy-version --policy-arn "$arn" --policy-document "file://$out" --set-as-default >/dev/null
      echo "  updated"
    fi
  else
    echo "$name: will be created ($size characters of 6144 allowed)"
    $APPLY && { aws iam create-policy --policy-name "$name" --policy-document "file://$out" >/dev/null; echo "  created"; }
  fi
done

# ---- 2. attach ---------------------------------------------------------------------
say "2. Attach to $ROLE"
attached="$(aws iam list-attached-role-policies --role-name "$ROLE" --query 'AttachedPolicies[].PolicyArn' --output text)"
for kind in compute data; do
  arn="arn:aws:iam::$ACCOUNT_ID:policy/$PREFIX-$kind"
  if grep -qF "$arn" <<<"$attached"; then
    echo "$PREFIX-$kind: already attached"
  else
    echo "$PREFIX-$kind: will be attached"
    $APPLY && { aws iam attach-role-policy --role-name "$ROLE" --policy-arn "$arn"; echo "  attached"; }
  fi
done

# ---- 3. the explicit deny ----------------------------------------------------------
say "3. Explicit deny on $ROLE (inline policy $INLINE_POLICY)"
aws iam get-role-policy --role-name "$ROLE" --policy-name "$INLINE_POLICY" --query PolicyDocument --output json > "$WORK/inline.old.json"
jq '(.Statement[] | select(.Effect == "Deny") | .Action) |= (map(select(. != "cloudformation:ExecuteChangeSet")))' \
  "$WORK/inline.old.json" > "$WORK/inline.new.json"
if [ "$(jq -S . "$WORK/inline.old.json")" = "$(jq -S . "$WORK/inline.new.json")" ]; then
  echo "ExecuteChangeSet is not denied (already removed)."
else
  echo "Deny before: $(jq -c '[.Statement[]|select(.Effect=="Deny")|.Action]' "$WORK/inline.old.json")"
  echo "Deny after:  $(jq -c '[.Statement[]|select(.Effect=="Deny")|.Action]' "$WORK/inline.new.json")"
  if $APPLY; then
    backup="./$INLINE_POLICY.backup-$(date +%Y%m%d-%H%M%S).json"
    cp "$WORK/inline.old.json" "$backup"
    aws iam put-role-policy --role-name "$ROLE" --policy-name "$INLINE_POLICY" --policy-document "file://$WORK/inline.new.json"
    echo "  updated. The previous policy is saved in $backup"
  fi
fi
# Other things that can still block execution. They cannot be changed from here.
boundary="$(aws iam get-role --role-name "$ROLE" --query 'Role.PermissionsBoundary.PermissionsBoundaryArn' --output text)"
[ "$boundary" != "None" ] && echo "NOTE: the role has a permissions boundary ($boundary). It must allow these actions too."
echo "NOTE: an organization SCP that denies cloudformation:ExecuteChangeSet would also block it. The check below shows it."

# ---- 4. verify ---------------------------------------------------------------------
say "4. Check with the IAM policy simulator (changes nothing)"
if ! $APPLY; then
  echo "Skipped in a dry run, because the policies are not attached yet. Run with --apply."
else
  echo "Waiting 15 seconds for IAM changes to spread..."
  sleep 15
  ROLE_ARN="arn:aws:iam::$ACCOUNT_ID:role/$ROLE"
  stack="arn:aws:cloudformation:$REGION:$ACCOUNT_ID:stack/amplify-$DEP_NAME-admin-dev/00000000-0000-0000-0000-000000000000"
  fail=0
  check() {  # action  resource  expected-decision  [extra simulator args...]
    local action="$1" resource="$2" want="$3"; shift 3
    local got
    got="$(aws iam simulate-principal-policy --policy-source-arn "$ROLE_ARN" --action-names "$action" \
            --resource-arns "$resource" "$@" --query 'EvaluationResults[0].EvalDecision' --output text 2>&1)" || true
    if [ "$got" = "$want" ]; then printf 'ok    %-34s %s\n' "$action" "$want"
    else printf 'FAIL  %-34s expected %s, got %s\n' "$action" "$want" "$got"; fail=1; fi
  }
  check cloudformation:ExecuteChangeSet "$stack" allowed
  check cloudformation:ExecuteChangeSet "arn:aws:cloudformation:$REGION:$ACCOUNT_ID:stack/some-other-stack/1" implicitDeny
  check cloudformation:DeleteStack "$stack" explicitDeny
  check lambda:UpdateFunctionCode "arn:aws:lambda:$REGION:$ACCOUNT_ID:function:amplify-$DEP_NAME-admin-dev-x" allowed
  check dynamodb:UpdateTable "arn:aws:dynamodb:$REGION:$ACCOUNT_ID:table/amplify-$DEP_NAME-admin-dev-x" allowed
  check dynamodb:DeleteTable "arn:aws:dynamodb:$REGION:$ACCOUNT_ID:table/amplify-$DEP_NAME-admin-dev-x" explicitDeny
  check dynamodb:PutItem "arn:aws:dynamodb:$REGION:$ACCOUNT_ID:table/amplify-$DEP_NAME-admin-dev-x" implicitDeny
  check s3:DeleteBucket "arn:aws:s3:::amplify-$DEP_NAME-lambda-dev-x" explicitDeny
  check s3:GetObject "arn:aws:s3:::amplify-$DEP_NAME-lambda-dev-x/key" implicitDeny
  if [ "$fail" -ne 0 ]; then
    echo; echo "Some checks failed. Do not turn automatic execution on yet." >&2; exit 1
  fi
  echo "All checks passed."
fi

say "Done"
if $APPLY; then
  cat <<EOF
The role is ready. Automatic execution is still OFF. To turn it on, after a first dry run
(see the last step of "Setting up the role for automatic execution"):

  gh variable set AUTO_EXECUTE_CHANGESETS --env development --body true

To turn it off again:

  gh variable delete AUTO_EXECUTE_CHANGESETS --env development
EOF
else
  echo "Dry run only. Run again with --apply to make these changes."
fi
