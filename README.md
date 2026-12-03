# Claude PR review on Amazon Bedrock

Automatic Claude review of pull requests in ets-berkeley-edu repos. Inference runs in our AWS account through
Amazon Bedrock; GitHub authenticates to AWS with OIDC, so no AWS keys or Anthropic API keys are stored anywhere.

| Piece | File | Where it lives |
| - | - | - |
| IAM role (Bedrock invoke only, OIDC-trusted) | [aws/claude-pr-review-role.yaml](aws/claude-pr-review-role.yaml) | CloudFormation stack, once per AWS account |
| Reusable review workflow (prompt, model, tools) | [.github/workflows/claude-review.yml](.github/workflows/claude-review.yml) | This repo, `ets-berkeley-edu/claude-pr-review` |
| Caller workflow, ~20 lines | [examples/caller-claude-review.yml](examples/caller-claude-review.yml) | Each repo that opts in |
| The repos the role trusts | [allowed-repos.txt](allowed-repos.txt) | This repo; a merge to main updates the role |
| Repos that may never be added | [denied-repos.txt](denied-repos.txt) | This repo; empty for now |
| Deployer role (changes only the review role's trust list) | [aws/claude-pr-review-deployer.yaml](aws/claude-pr-review-deployer.yaml) | CloudFormation stack, once per AWS account |
| Alert on any change to the roles' trust or permissions | [aws/claude-pr-review-trust-alert.yaml](aws/claude-pr-review-trust-alert.yaml) | CloudFormation stack in us-east-1, once per AWS account |
| Allowlist workflows and tools | [update-trust.yml](.github/workflows/update-trust.yml), [check-allowlist.yml](.github/workflows/check-allowlist.yml), [scripts/](scripts/) | This repo |

The AWS piece is standalone CloudFormation rather than Terraform because repos differ: Serena and BMU use
Terraform, others use none, and one shared role shouldn't belong to any single repo's state.

## One-time setup

1. **Bedrock model access.** In the Bedrock console (Model catalog), submit the Anthropic use-case form if the
   account hasn't, and make sure Claude Opus 5.5 is available for the `us.` cross-region profile.

2. **Deploy the role.** This needs IAM rights to create roles. In the UC Berkeley account the RTL-Developer
   permission set doesn't have them (it can't even list OIDC providers), so Ops deploys it, as with Serena's
   pipeline roles. Set `CreateOidcProvider=true` only if the account has no GitHub OIDC provider yet (Serena's
   open question DP2 to Ops).

   Each repo is identified by its OIDC subject, exactly as GitHub issues it. Repos with immutable subjects (as
   cspace-media-server has) include numeric IDs:

   ```bash
   gh api repos/ets-berkeley-edu/cspace-media-server/actions/oidc/customization/sub
   ```

   Use its `sub_claim_prefix` (if there is none, the subject is `repo:OWNER/REPO`):

   ```bash
   aws cloudformation deploy --stack-name claude-pr-review --template-file aws/claude-pr-review-role.yaml --capabilities CAPABILITY_NAMED_IAM --parameter-overrides GitHubSubjects=repo:ets-berkeley-edu@283538/cspace-media-server@1410958489
   ```

   ```bash
   aws cloudformation describe-stacks --stack-name claude-pr-review --query "Stacks[0].Outputs[?OutputKey=='RoleArn'].OutputValue" --output text
   ```

   Add `SecurityAlertEmail=<team list>` to also create the encrypted SNS topic for private security alerts
   (see Behavior). The address must confirm the subscription email from AWS.

3. **Org secrets.** In the ets-berkeley-edu org settings, add the Actions secrets `CLAUDE_REVIEW_AWS_ROLE_ARN` (the
   `RoleArn` output) and `CLAUDE_REVIEW_SECURITY_TOPIC_ARN` (the `SecurityAlertTopicArn` output), with repository
   access set to **selected repositories**. (Not strictly secret, but it keeps the account number out of public
   files.)

4. **Publish this repo** as `ets-berkeley-edu/claude-pr-review` (public, so other org repos can call the workflow).
   Tag a release and pin callers to its commit SHA.

5. **The allowlist deployer**, so adding repos never needs AWS access again. Ops deploys the deployer role once:

   ```bash
   aws cloudformation deploy --region us-west-2 --stack-name claude-pr-review-deployer --template-file aws/claude-pr-review-deployer.yaml --capabilities CAPABILITY_NAMED_IAM --tags Project=claude-pr-review
   ```

   Its default `GitHubDeploySubject` is this repo's subject plus `:environment:aws-trust`. The role can only run
   change sets on the `claude-pr-review` stack, and its only IAM write is the review role's trust policy.

   IAM can't limit what that write puts in the trust policy, so two controls sit around it: an Ops approval on
   every run (the `aws-trust` environment, below), and an email alert on every change. Before deploying, Ops
   checks that the review stack has no service role (this should print `None`; a service role would replace the
   deployer's limits with its own):

   ```bash
   aws cloudformation describe-stacks --region us-west-2 --stack-name claude-pr-review --query "Stacks[0].RoleARN" --output text
   ```

   Then the alert, in **us-east-1** (IAM's API events reach EventBridge only there; it needs a CloudTrail trail that
   records write management events in us-east-1). Use a team list, not a person, and confirm the subscription:

   ```bash
   aws cloudformation deploy --region us-east-1 --stack-name claude-pr-review-trust-alert --template-file aws/claude-pr-review-trust-alert.yaml --parameter-overrides AlertEmail=<team list address> --tags Project=claude-pr-review
   ```

   Then, in this repo (an admin):

   - **Branch protection on `main`:** require a pull request with one approval, dismiss stale approvals when new
     commits are pushed, require approval of the most recent push, and include administrators, so every change
     to `allowed-repos.txt` is reviewed as merged. Don't make **Check allowlist** a required check: it only runs
     when the lists, scripts or workflows change, so other pull requests would wait for it forever.
   - **Environment `aws-trust`:** Settings > Environments > New environment.
     - **Required reviewers:** the Ops approvers (people or an Ops team). Check **Prevent self-review** and
       uncheck **Allow administrators to bypass configured protection rules**. Every run then waits for an Ops
       approval before it can sign in to AWS, so a trust change needs a reviewed merge *and* an Ops approval.
     - **Deployment branches and tags:** Selected branches and tags, add `main`.
     - **Environment secret** `AWS_TRUST_DEPLOYER_ROLE_ARN`: the stack's `DeployerRoleArn` output.

     Approvers: open the waiting run, check what changed in `allowed-repos.txt` (and in `scripts/`, `aws/` or
     `.github/`, which decide what the run does) since the last approved run, then approve. If a newer run is
     waiting, approve that one: a run whose commit is no longer main's head stops without changing anything.
     Each change then arrives as an alert naming `update-trust-<run id>`.
   - Run **Update review role trust** once by hand (Actions tab). With the list matching the stack, it should say
     there's nothing to do.

## Adding a repo

From a clone of this repo, with `gh` signed in:

```bash
scripts/add-repo --dry-run ets-berkeley-edu/REPO "Code only, no student data"
```

```bash
scripts/add-repo ets-berkeley-edu/REPO "Code only, no student data"
```

The second argument is the data classification note: PR diffs go to Bedrock in our AWS account, so say why this
repo may send them. Public repos are fine: everything in them, pull requests included, is already public. A
private repo may hold data that must not leave GitHub: the script refuses it unless you pass `--private`, and the
note must say who cleared it (for example "Code only; cleared by the system owner, 2026-12-10"). Its allowlist
pull request's title starts with `[private repo]` so the reviewer checks that. Nothing else checks it: CI
doesn't look up visibility, so a private repo added to `allowed-repos.txt` by hand is caught only by its reviewer. The script:

1. Refuses a repo listed in [denied-repos.txt](denied-repos.txt). Looks up the repo's OIDC subject and visibility on
   GitHub and checks it (`scripts/trust.py check`: right org, no wildcards or duplicates, not denied, and the trust
   policy still fits IAM's size limit).
2. Opens a pull request here adding the repo to [allowed-repos.txt](allowed-repos.txt). Once it's reviewed and
   merged, **Update review role trust** updates the role. Nobody touches AWS.
3. Opens a pull request in the repo adding `.github/workflows/claude-review.yml`, pinned to this repo's `main`
   (`--sha` to pin another commit). Merge it after step 2's run has passed.
4. Adds the repo to both org secrets' selected repositories, if your token has `admin:org`; otherwise it tells you
   what an org owner has to do.

Optional: a `CLAUDE.md` at the repo root gives Claude project-specific review rules.

## Removing a repo

```bash
scripts/remove-repo --dry-run ets-berkeley-edu/REPO
```

```bash
scripts/remove-repo ets-berkeley-edu/REPO
```

The script:

1. Opens a pull request in the repo deleting `.github/workflows/claude-review.yml`. **Merge it first**: if the repo
   came off the AWS role while the workflow was still there, its pull requests would get a failing review check.
   An archived or deleted repo gets no pull request.
2. Opens a pull request here removing the repo, and the comment above it, from `allowed-repos.txt`. Once it's
   reviewed and merged, **Update review role trust** takes the repo off the role.
3. Ends by printing the last step: once both are merged, take the repo off both org secrets' selected
   repositories (an org owner, or the `gh api` commands it prints, with an `admin:org` token). It doesn't do this
   itself, because the repo's review check would fail until the pull request in step 1 is merged.

Add `--deny "reason; decided by NAME"` to also put the repo in [denied-repos.txt](denied-repos.txt) in the same
pull request, so it can't be added again. `--deny` also works for a repo that was never allowed.

The allowlist can't be emptied: the stack needs at least one repo, so the script refuses to remove the last one.
Removing every repo means deleting the stack, which is an Ops job.

## Denying a repo

To deny a repo, public or private, add it to [denied-repos.txt](denied-repos.txt) with a comment saying why and who
decided (or use `scripts/remove-repo --deny`). `add-repo`, the **Check allowlist** pull request check and **Update
review role trust** all refuse a denied repo, including one added to `allowed-repos.txt` by hand. If it's already
allowed, remove it from `allowed-repos.txt` in the same pull request.

## Limits and alternatives

**Size limit.** IAM allows a 2,048-character trust policy by default, about 22 repos. `scripts/trust.py check`
fails before that; then ask Ops to raise the account's "Role trust policy length" quota to 4,096 (about 48 repos)
and set the repository variable `TRUST_MAX_POLICY_CHARS` to `4096` (Settings > Secrets and variables > Actions >
Variables). Both workflows and `scripts/update-trust.sh` read it.

**By hand** (if the deployer isn't set up): Ops runs `AWS_REGION=us-west-2 scripts/update-trust.sh` with their own
credentials after the list is merged. `--dry-run` creates and checks the change set without executing it.

A wildcard subject such as `repo:ets-berkeley-edu@283538/*` would avoid the list, but it would let any org repo,
including private ones nobody has cleared, send code to Bedrock by adding a workflow. `scripts/trust.py` refuses wildcards.

Public and private repos both work. This repo must stay public so private repos can call its workflow (a
private callee would need its Actions access setting opened to the org). Private repos use Actions minutes from
the org's plan; public repos don't.

## Behavior

- Runs on PR open, push, reopen and ready-for-review. Skips drafts, bot PRs and **fork PRs** (GitHub gives fork
  runs no OIDC token; this is deliberate: `pull_request_target` is never used).
- Posts inline comments on findings, or one "no issues" comment. Comments describe the problem and the fix, never
  step-by-step exploitation.
- **Security issues outside the PR on public repos.** Comments on a public repo are public, and a flaw Claude notices
  in code the PR doesn't change may already be deployed. For critical or high severity issues of that kind,
  Claude posts only "possible security issue outside this PR's changes; maintainers notified privately", the
  details go by email through the SNS topic, and the check fails. Problems in lines the PR adds or changes are
  already public in the diff, so they get normal inline comments. Private repos get inline comments for everything.
- Claude's transcript stays out of the job log (Actions logs of public repos are public). The `show-full-output`
  input prints it for debugging, and only takes effect on private repos.
- Claude can read the checkout and the PR, and comment. It can't push, run arbitrary commands, or reach other AWS
  services.
- Bounded by `--max-turns 30`, a 20-minute job timeout, and cancel-on-new-push.

## Data handling

PR diffs and the files Claude reads are sent to Bedrock in our AWS account. AWS doesn't use Bedrock inputs to
train models or share them with Anthropic. Public repos need no clearance: their contents and pull requests are
already public. Before enabling a private repo, confirm with the system's owner that sending its code to Bedrock
fits its data classification (`scripts/add-repo --private`); the review prompt also flags personal data
showing up in diffs.

## Cost controls

- Deploy [aws/bedrock-budget.yaml](aws/bedrock-budget.yaml) (optional, separate stack): a monthly AWS Budget with
  email alerts. Claude on Bedrock is billed under per-model service names such as
  "Claude Opus 5.5 (Amazon Bedrock Edition)", so a filter on "Amazon Bedrock" alone misses it; the template's
  comments say how to confirm the names in Cost Explorer.
- Switch to Sonnet 5.5 per repo via the caller's `model` input (redeploy the role with `BedrockModel=claude-sonnet-5-5`
  or a second stack, since the role allows one model).
- Drop `synchronize` from the caller's trigger types to review only on open/ready instead of every push.
