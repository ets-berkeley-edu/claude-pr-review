#!/usr/bin/env bash
# Make the review role trust exactly the repos in allowed-repos.txt, by a change set on the role stack that only
# changes its GitHubSubjects parameter (previous template, every other parameter kept).
#
# Run by .github/workflows/update-trust.yml with the deployer role. To test from a laptop against a sandbox
# account: AWS_PROFILE=<profile> AWS_REGION=us-west-2 scripts/update-trust.sh [--dry-run]
#
#   scripts/update-trust.sh [--dry-run] [--help]
#
# Needs: aws (signed in to the account), python3. Environment: AWS_REGION (required); STACK (default
# claude-pr-review).
#
# TRUST_MAX_POLICY_CHARS raises the trust policy size check (default 2048) once Ops raises the IAM quota.
# --dry-run creates the change set, checks it, prints it and deletes it without executing it.
# Prints no ARNs or account numbers; in Actions, configure-aws-credentials also masks the account ID.
set -euo pipefail

# Prints the comment block at the top of this file.
usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit "${1:-2}"; }

dry_run=false
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=true ;;
    -h|--help) usage 0 ;;
    *) echo "unknown argument: $arg" >&2; usage ;;
  esac
done

stack="${STACK:-claude-pr-review}"
region="${AWS_REGION:?set AWS_REGION}"
here="$(cd "$(dirname "$0")" && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cf=(aws cloudformation --region "$region")

python3 "$here/trust.py" check

"${cf[@]}" describe-stacks --stack-name "$stack" --output json >"$tmp/stack.json"
current="$(python3 "$here/trust.py" current "$tmp/stack.json")"
desired="$(python3 "$here/trust.py" render)"

if [[ "$current" == "$desired" ]]; then
  echo "The role already trusts exactly the repos in allowed-repos.txt. Nothing to do."
  exit 0
fi

tr ',' '\n' <<<"$current" | sort >"$tmp/current.txt"
tr ',' '\n' <<<"$desired" | sort >"$tmp/desired.txt"
echo "Adding:";   comm -13 "$tmp/current.txt" "$tmp/desired.txt" | sed 's/^/  + /'
echo "Removing:"; comm -23 "$tmp/current.txt" "$tmp/desired.txt" | sed 's/^/  - /'

name="allowlist-$(date -u +%Y%m%d-%H%M%S)"
python3 "$here/trust.py" params "$tmp/stack.json" >"$tmp/params.json"

cleanup_change_set() {
  "${cf[@]}" delete-change-set --stack-name "$stack" --change-set-name "$name" >/dev/null 2>&1 || true
}

"${cf[@]}" create-change-set --stack-name "$stack" --change-set-name "$name" \
  --use-previous-template --capabilities CAPABILITY_NAMED_IAM \
  --parameters "file://$tmp/params.json" >/dev/null

if ! "${cf[@]}" wait change-set-create-complete --stack-name "$stack" --change-set-name "$name"; then
  echo "The change set failed:" >&2
  "${cf[@]}" describe-change-set --stack-name "$stack" --change-set-name "$name" \
    --query StatusReason --output text >&2 || true
  cleanup_change_set
  exit 1
fi

"${cf[@]}" describe-change-set --stack-name "$stack" --change-set-name "$name" --output json >"$tmp/change-set.json"
if ! python3 "$here/trust.py" verify-change-set "$tmp/change-set.json"; then
  cleanup_change_set
  exit 1
fi

if $dry_run; then
  echo "Dry run: the change set is as expected; deleting it without executing."
  cleanup_change_set
  exit 0
fi

"${cf[@]}" execute-change-set --stack-name "$stack" --change-set-name "$name"
if ! "${cf[@]}" wait stack-update-complete --stack-name "$stack"; then
  echo "The stack update failed. Recent events:" >&2
  "${cf[@]}" describe-stack-events --stack-name "$stack" --max-items 10 \
    --query "StackEvents[].[ResourceStatus,LogicalResourceId,ResourceStatusReason]" --output text >&2 || true
  exit 1
fi

"${cf[@]}" describe-stacks --stack-name "$stack" --output json >"$tmp/stack.json"
if [[ "$(python3 "$here/trust.py" current "$tmp/stack.json")" != "$desired" ]]; then
  echo "The stack updated, but its GitHubSubjects doesn't match allowed-repos.txt." >&2
  exit 1
fi
echo "Done: the role now trusts the repos in allowed-repos.txt."
