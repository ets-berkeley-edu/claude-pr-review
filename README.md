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

5. **The allowlist deployer**, so adding repos never needs AWS access again.

   **First, before `.github/workflows/update-trust.yml` is on `main`:** create the `aws-trust` environment with its
   protection rules (below; the secret can wait). If a workflow names an environment that doesn't exist, GitHub
   creates it with **no protection rules**, so the first run would have no Ops approval and no branch limit. A run
   before the secret exists fails at the AWS sign-in step and changes nothing.

   Ops deploys the deployer role once:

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

   In this repo (an admin; the environment's protection rules come first, as above):

   - **Branch protection on `main`:** require a pull request with one approval, dismiss stale approvals when new
     commits are pushed, require approval of the most recent push, and include administrators, so every change
     to `allowed-repos.txt` is reviewed as merged. Also require the status check `check` (**Check allowlist**,
     from GitHub Actions), so a list that fails it can't be merged. It runs on every pull request; don't give
     it a path filter, or the pull requests it skips would wait for it forever.
   - **Environment `aws-trust`:** Settings > Environments > New environment.
     - **Required reviewers:** the Ops approvers (people or an Ops team). Check **Prevent self-review** and
       uncheck **Allow administrators to bypass configured protection rules**. Every run then waits for an Ops
       approval before it can sign in to AWS, so a trust change needs a reviewed merge *and* an Ops approval.
     - **Deployment branches and tags:** Selected branches and tags, add `main`.
     - **Environment secret** `AWS_TRUST_DEPLOYER_ROLE_ARN`: the stack's `DeployerRoleArn` output, once Ops
       has deployed it.

     Approvers: open the waiting run, check what changed in `allowed-repos.txt` (and in `scripts/`, `aws/` or
     `.github/`, which decide what the run does) since the last approved run, then approve. If a newer run is
     waiting, approve that one: a run whose commit is no longer main's head stops without changing anything.
     Each change then arrives as an alert naming `update-trust-<run id>`.
   - Run **Update review role trust** once by hand (Actions tab). With the list matching the stack, it should say
     there's nothing to do.

6. **A change to the role template** (`aws/claude-pr-review-role.yaml`) needs Ops: the update-trust workflow
   changes only `GitHubSubjects` and always keeps the deployed template. Ops updates the stack with the new
   template and every parameter as it is: first a change set to inspect (it should be one `Modify` of
   `ReviewRole`, or whatever the template change says), then run it:

   ```bash
   aws cloudformation deploy --region us-west-2 --stack-name claude-pr-review --template-file aws/claude-pr-review-role.yaml --capabilities CAPABILITY_NAMED_IAM --no-execute-changeset
   ```

   For an existing stack, `deploy` keeps the current value of every parameter not given in
   `--parameter-overrides`; check in the change set that `GitHubSubjects` and `SecurityAlertEmail` are unchanged.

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
pull request's title starts with `[private repo]` so the reviewer checks that. The same rule holds however a repo
gets on the list: `scripts/trust.py check --visibility` (in **Check allowlist**, weekly, and before every
**Update review role trust** run) looks up each listed repo, and fails for one that isn't public, or that its
token can't read, unless the comment above its line says who cleared it ("cleared by ..."). A repo made private
after it was added fails the weekly check until its note says who cleared it, or it's removed. The script:

1. Refuses a repo listed in [denied-repos.txt](denied-repos.txt). Looks up the repo's OIDC subject and visibility on
   GitHub and checks it (`scripts/trust.py check`: right org, no wildcards or duplicates, not denied, and the trust
   policy still fits IAM's size limit).
2. Opens a pull request here adding the repo to [allowed-repos.txt](allowed-repos.txt). Once it's reviewed and
   merged, **Update review role trust** updates the role. Nobody touches AWS.
3. Creates the repo's `security-signoff` environment, unless it exists: required reviewers the RTL Ops team,
   **Prevent self-review** on, administrators can't bypass, no secrets. It does this before the caller exists,
   because GitHub would create a missing environment with no reviewers. This needs repo admin; otherwise it
   prints the steps for a repo admin. A private repo gets no environment: its sign-off is a pull request review
   ([Behavior](#behavior)).
4. Opens a pull request in the repo adding `.github/workflows/claude-review.yml`, pinned to this repo's latest
   release tag (`--sha` to pin another commit), and adding `/.github/ @ets-berkeley-edu/rtl-ops` to the end of its
   CODEOWNERS (`.github/CODEOWNERS` if it has none). If the repo has no Dependabot config, it also adds
   [`.github/dependabot.yml`](examples/dependabot.yml): weekly update pull requests for its GitHub Actions, so the
   pin follows this repo's releases. It never changes a config that's there; if that one doesn't cover GitHub
   Actions, it tells you what to add. Merge the pull request after step 2's run has passed.
5. Adds the repo to both org secrets' selected repositories, if your token has `admin:org`; otherwise it tells you
   what an org owner has to do.

It refuses a repo the RTL Ops team can't **write** to, and prints the command to grant it: GitHub silently
ignores a code owner without write access. A pull request runs the caller workflow from its own branch, so
without the code-owner review a PR could edit the caller to drop the sign-off, or add a job with the same check
name.

Then, once the caller pull request is merged, a repo admin runs:

```bash
scripts/require-signoff ets-berkeley-edu/REPO
```

It checks the repo is ready (the caller on the default branch pins a commit with the `security-signoff` job and
grants `actions: read`; in a public repo, the environment has required reviewers; in a private one, the pinned
version supports sign-off by pull request review and its approvers can read the repo), then makes the default branch require the checks
`review / review` and `review / security-signoff` (source: GitHub Actions) and a review from code owners. If the
repo's rulesets already require all three, it changes nothing; otherwise it creates or updates its own ruleset,
"Claude PR review". Both checks report on every pull request: skipped jobs count as passing. Open pull requests
report `security-signoff` only after the default branch is merged into them. `--dry-run` shows what it would do.

From then on, changes reach the default branch only through a pull request that passes both checks; direct pushes
are refused. Changes under `.github/` need an RTL Ops approval.

**If the review checks block every pull request** (for example, because AWS or Claude is down), a repo admin can
turn the requirement off:

```bash
scripts/require-signoff --remove ets-berkeley-edu/REPO
```

Until it's turned back on, pull requests can merge without a review or a security sign-off, and direct pushes may
work again. When the problem is fixed, run `scripts/require-signoff ets-berkeley-edu/REPO`.

**Before making a listed repo private:** move its caller to a release that supports sign-off in private repos, and put
who cleared it for Bedrock in its note in `allowed-repos.txt`. Afterwards, run `scripts/require-signoff` on it again:
it checks that the sign-off can work. With an older version, a pull request with a serious finding can't be signed off.

Optional: a `CLAUDE.md` at the repo root gives Claude project-specific review rules.

## Removing a repo

```bash
scripts/remove-repo --dry-run ets-berkeley-edu/REPO
```

```bash
scripts/remove-repo ets-berkeley-edu/REPO
```

The script:

1. Runs `scripts/require-signoff --remove`, so the default branch stops requiring the review checks (it deletes
   the "Claude PR review" ruleset and takes the two checks out of any other ruleset; code-owner review stays).
   Otherwise every pull request, the next one included, would wait for checks nothing reports. Needs repo admin.
   Then it opens a pull request in the repo deleting `.github/workflows/claude-review.yml`. **Merge it first**: if
   the repo came off the AWS role while the workflow was still there, its pull requests would get a failing review
   check. An archived or deleted repo gets neither. The `security-signoff` environment and the CODEOWNERS line stay;
   they're harmless.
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

## Scripts

Every script prints its usage with `--help`.

| Script | What it does | Who runs it | Needs |
| - | - | - | - |
| `scripts/add-repo [--dry-run] [--private] [--sha SHA] OWNER/REPO "note"` | Opens the allowlist and caller pull requests for a new repo, and creates its sign-off environment ([Adding a repo](#adding-a-repo)) | Anyone on the team | `gh` signed in, `git`, `python3`; repo admin for the environment; `admin:org` for the org secrets |
| `scripts/require-signoff [--dry-run] [--remove] OWNER/REPO` | Requires the review checks and code-owner review on the default branch, after the caller is merged; `--remove` undoes it ([Adding a repo](#adding-a-repo)) | A repo admin | `gh` signed in, `git`, `python3` |
| `scripts/remove-repo [--dry-run] [--deny "reason"] OWNER/REPO` | Opens the caller-removal and allowlist pull requests ([Removing a repo](#removing-a-repo)) | Anyone on the team | `gh` signed in, `git`, `python3`; repo admin for the rulesets |
| `scripts/update-trust.sh [--dry-run]` | Makes the review role trust exactly `allowed-repos.txt`, through a checked change set | The **Update review role trust** workflow; Ops by hand if the deployer isn't set up | `aws` signed in, `python3`, `AWS_REGION` |
| `scripts/trust.py check` (and other subcommands) | Checks the lists: format, org, no wildcards or duplicates, not denied, size | CI on every pull request that touches the lists; the scripts above | `python3` (standard library only) |

Run `add-repo` and `remove-repo` from a clean clone of this repo. Try `--dry-run` first: it checks everything and
shows the changes without pushing or opening anything. Both read the lists as merged on `main`, and both return
you to the branch you started on, even if they fail.

The review workflow's private-repo sign-off step has tests, which run on every pull request here (`tests.yml`). They
need bash and `jq`: `python3 -m unittest discover -s tests`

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

- Runs on PR open, push, reopen and ready-for-review. Skips drafts, Dependabot's PRs and **fork PRs** (GitHub gives
  fork runs no OIDC token, and Dependabot's runs no Actions secrets; this is deliberate: `pull_request_target` is
  never used). A skipped job counts as a passing check, so those PRs merge without a review or a sign-off.
  PRs from any other GitHub App are reviewed like a person's. An app whose runs don't get the repo's secrets fails
  its review and is blocked until someone decides: review it, or add it to the skip in `claude-review.yml`.
- Posts inline comments on findings, or one "no issues" comment. Comments describe the problem and the fix, never
  step-by-step exploitation.
- **Security issues outside the PR on public repos.** Comments on a public repo are public, and a flaw Claude notices
  in code the PR doesn't change may already be deployed. For any security, secrets, personal-data or logging issue
  of that kind, whatever its severity, Claude posts only "possible security issue outside this PR's changes;
  maintainers notified privately", and the details go by email through the SNS topic. Only critical and high ones
  need the sign-off below. Problems in lines the PR adds or changes are already public in the
  diff, so they get normal inline comments. Private repos get inline comments for everything.
- **A security issue needs a sign-off before merging.** When the review finds any critical or high severity security,
  secrets or personal-data issue (inline, or sent privately as above), the **security-signoff** job runs and waits
  for an approval. In a public repo, that's in the repo's `security-signoff` environment, whose required reviewer is
  the RTL Ops team (private repos: see below). The approver reads the inline comments or the alert email, then
  approves (the PR can merge) or rejects (the check fails). Without such a finding the job is skipped, which passes a required check. A new push starts a new review,
  so an approval never carries over to new code. The job confirms that someone other than the PR author approved,
  so an environment left without reviewers fails instead of passing. This rests on Claude's severity judgment: a
  missed finding means no sign-off.

  **To sign off in a public repo** (RTL Ops): approving the pull request itself (Review changes > Approve) does **not**
  count. On the pull request, click **Details** next to **review / security-signoff** (or open the run from the Actions tab), then
  **Review deployments**, tick **security-signoff**, and **Approve and deploy**. **Reject** fails the check.

  **To sign off in a private repo:** GitHub's Team plan has no required reviewers for private repos' environments, so
  there the **security-signoff** check fails until a sign-off approver approves the pull request itself. The approvers
  are listed in `SIGNOFF_APPROVERS` in `claude-review.yml`. Read the findings, choose **Review changes > Approve** with
  a comment saying why it's safe to merge, then open the failed check and choose **Re-run failed jobs** (not **Re-run
  all jobs**, which starts a new review and needs a new approval). An approval counts only if:

  - it's from someone on the list who isn't the PR's author or the person whose push started the run;
  - it's for the PR's latest commit, and given after Claude's review of it finished;
  - it's still that person's latest verdict: not dismissed, and not followed by a request for changes.

  Or fix the problem and push: if the new review has no serious finding, no approval is needed. The list is in the
  workflow because a pull request can change its own caller's inputs, and anyone with write access can set a repo's
  Actions variables. Changing it takes a new release, then a new pin in each private repo.
- Claude's transcript stays out of the job log (Actions logs of public repos are public). The `show-full-output`
  input prints it for debugging, and only takes effect on private repos.
- Claude can read the checkout and the PR, and comment. It can't push, run arbitrary commands, or reach other AWS
  services. Its tool list is strict (`--permission-mode default`): claude-code-action's default, auto mode, would
  let a safety check run tools outside the list. Read, Glob and Grep reach only the checkout (`./**`), not the
  rest of the runner, where the job's AWS credentials and GitHub token are readable (`/proc/*/environ`). So text
  planted in a PR or a comment can't have Claude read them and post them in a comment. Its allowed `gh` commands
  can't expand variables or run nested commands; Claude Code refuses those.
- A PR can't instruct its own review. Claude's instructions and settings (`CLAUDE.md`, `AGENTS.md`, `.claude/`,
  `.mcp.json`) come from the base branch: claude-code-action restores the root ones, and the workflow removes any
  the PR adds or changes in subdirectories. Claude reviews those changes in the diff like any other code.
- Bounded by `--max-turns 30`, a 20-minute job timeout, and cancel-on-new-push.

## Data handling

PR diffs and the files Claude reads are sent to Bedrock in our AWS account. AWS doesn't use Bedrock inputs to
train models or share them with Anthropic. Public repos need no clearance: their contents and pull requests are
already public. Before enabling a private repo, confirm with the system's owner that sending its code to Bedrock
fits its data classification (`scripts/add-repo --private`); the review prompt also flags personal data
showing up in diffs.

Inference stays in the US. The role allows only the `us.` cross-region profile, called in a US region, and the
models it routes to in US regions (us-east-1, us-east-2 and us-west-2 today). The `global.` profile and other
geographies' profiles are denied. A pull request runs its own branch's caller, so it could change the `model` or
`aws-region` input; the review job checks both before signing in to AWS, and the role denies anything else anyway.

## Security

This section answers the questions a security review of the allowlist deployer usually asks, including the
limits that remain.

### Who can update the review role's trust list

- **One job only.** The deployer role trusts a single GitHub OIDC subject, matched exactly with no wildcard: this
  repo's immutable subject (it includes the repo's numeric ID) plus `:environment:aws-trust`. Another repo, a
  fork or a branch gets a different subject. A repo renamed, transferred, or deleted and recreated under the same
  name has a new ID, and it isn't trusted.
- **Only from `main`, after review.** The `aws-trust` environment accepts deployments from `main` only, and
  `main` requires a reviewed pull request (stale approvals dismissed, last-push approval, enforced for admins).
- **Only after an Ops approval.** Each run waits for a required reviewer from Ops, with self-review blocked and
  admin bypass off. The job can't get AWS credentials until it's approved. A trust change needs a reviewed merge
  *and* an Ops approval.
- **Only main's current commit.** A re-run of an older run stops without changing anything, so it can't put back
  an older list.

### What the deployer role can do

- Create, check, run and delete change sets on the `claude-pr-review` stack only. It has no `DeleteStack`, and
  no access to any other stack.
- One IAM write, `iam:UpdateAssumeRolePolicy`, on the review role only, plus reads of that role. It can't change
  the role's permissions, touch any other role, or create or delete any AWS resource.
- With no CloudFormation service role, CloudFormation acts with the deployer's own permissions, so a change set
  that tries anything else fails and rolls back. In a sandbox test, the IAM policy simulator denied everything
  beyond these permissions.
- Sessions last at most one hour. Each is named `update-trust-<run id>`, so CloudTrail and the alerts tie every
  change to its workflow run.

### The worst case

IAM can't limit what `UpdateAssumeRolePolicy` writes. Whoever controls a run could therefore make the review role
trust anyone, or break the trust list so reviews stop. The review role itself can only invoke one Claude model on
Bedrock, in the US, and publish to its security-alert topic, so the worst case is someone else using that model at our cost,
and email to the security-alert list that looks like a review's private finding. No other role, resource or data
in the account is reachable from it.

In normal operation the role trusts only jobs of this repo's reusable review workflow (the token's
`job_workflow_ref`), in pull_request runs of the listed repos. A workflow someone adds to a listed repo can't use
the role, even from a branch of that repo. What a listed repo's caller still controls is the workflow's inputs:
`extra-instructions` can steer the review, so a security-alert email is a lead to check, not proof. Each one
names its pull request. And anyone who can push a branch to this repo could point a caller at a changed copy of
the workflow on that branch: keep write access to this repo as narrow as merge rights. The checks in `scripts/` (no wildcards, this
org only, exactly one change to `ReviewRole`) live in this repo, so they're defense in depth. The real controls
are the reviewed merge, the Ops approval and the alert.

### Detection

[aws/claude-pr-review-trust-alert.yaml](aws/claude-pr-review-trust-alert.yaml) emails a team list on any trust or
permission change to the review role or the deployer role. The alert covers changes by anyone, by any route
(CloudFormation or a direct IAM call), and failed attempts too. It must be deployed in us-east-1 and needs a
CloudTrail trail recording write management events there. Tested in a sandbox: each change alerted within about
five minutes; with no trail, nothing alerted. EventBridge can send the same events to a SIEM or Security Hub as
well as email.

It also emails on any change to the account's OIDC identity providers (one created, deleted, or with a client ID
or thumbprint changed). Both roles trust the GitHub provider, so such a change can alter who may assume them
without touching either role. Other roles in the account trust that provider too, so these alerts aren't always
about the reviews; nothing in this repo's workflows makes such a change.

The security-alert topic, which carries private reports of issues in possibly deployed code, has a topic policy:
only the address in `SecurityAlertEmail` may subscribe, and only the review role may publish. Its changes aren't
alerted on: SNS events stay in the topic's region, and the alert stack is in us-east-1.

**If an alert can't be matched to an approved run or a CS ticket:**

1. Stop further changes: Ops deletes the `claude-pr-review-deployer` stack. (Removing the environment secret
   isn't enough: the role ARN isn't really secret.)
2. Put the trust list back: Ops runs `AWS_REGION=us-west-2 scripts/update-trust.sh` with their own credentials,
   from a known-good `main`.
3. Look in CloudTrail for the change and the session that made it, then check Bedrock usage in Cost Explorer
   for the period.

### Supply chain

- The allowlist workflows use only `actions/checkout` and `aws-actions/configure-aws-credentials`; the review
  workflow also uses `anthropics/claude-code-action`. Every action is pinned to a commit SHA, checkout keeps no
  credentials, and the allowlist workflows start with no permissions and grant each job only what it needs.
- Dependabot (`.github/dependabot.yml`) opens weekly pull requests to move those pins. `claude-code-action` gets a
  pull request of its own: before merging it, check its release notes for changes to the config files it restores
  from the base branch and to its permission mode, which the review's safety relies on.
- The scripts use the Python standard library only; nothing is installed at run time.
- This repo is public on purpose (private repos must be able to call its workflow). It holds no secrets,
  account numbers or role ARNs; the design doesn't depend on being hidden.

### Known limits

- **GitHub admins can change the environment.** An org owner or repo admin can edit `aws-trust`, removing the
  required reviewers, and then run the job. Admin bypass is off, but GitHub can't stop an admin from changing the
  rule itself. Such a change is in GitHub's audit log, and the trust change it allows still alerts.
- **Direct IAM calls cause drift.** The deployer holds `UpdateAssumeRolePolicy` itself (there's no CloudFormation
  service role), so a run could call IAM directly instead of using a change set. The ceiling is the same, but the
  stack would drift from the role. The alert fires either way, and CloudFormation drift detection shows it.
- **Approvers don't see the AWS change before approving.** The job computes the change set only after approval.
  Approvers check what changed on `main` since the last approved run (`allowed-repos.txt`, and `scripts/`, `aws/`
  and `.github/`, which decide what the run does).
- **The budget warns; it doesn't stop.** [aws/bedrock-budget.yaml](aws/bedrock-budget.yaml) emails at a threshold.
  For a hard limit, add a Budgets action that denies the review role, or lower the account's Bedrock quota for the
  model.
- **The alert needs a trail it can use.** It was tested with an account trail. If the account relies on an AWS
  Organizations trail, confirm that its events reach EventBridge in this account.
- **People are the boundary.** Anyone who can merge to `main` and get an Ops approval can change
  the list. Keep the approvers few, and prefer a team to one person, so approvals don't stall when someone is out
  (a waiting run expires after 30 days).

## Cost controls

- Deploy [aws/bedrock-budget.yaml](aws/bedrock-budget.yaml) (optional, separate stack): a monthly AWS Budget with
  email alerts. Claude on Bedrock is billed under per-model service names such as
  "Claude Opus 5.5 (Amazon Bedrock Edition)", so a filter on "Amazon Bedrock" alone misses it; the template's
  comments say how to confirm the names in Cost Explorer.
- Switch to Sonnet 5.5 per repo via the caller's `model` input, `us.anthropic.claude-sonnet-5-5` (redeploy the role
  with `BedrockModel=claude-sonnet-5-5` or a second stack, since the role allows one model).
- Drop `synchronize` from the caller's trigger types to review only on open/ready instead of every push.
