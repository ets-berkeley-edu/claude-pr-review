#!/usr/bin/env python3
"""Manage the list of repos the github-claude-pr-review role trusts (allowed-repos.txt), and the repos that may
never be on it (denied-repos.txt).

Standard library only. Subcommands:

  check [--visibility] [--online] [--file F] [--denied D]
                           Validate allowed-repos.txt (or F): format, org, no wildcards, no duplicates, no repo
                           listed in denied-repos.txt (or D), and the size of the trust policy it produces. --online also asks GitHub (gh CLI) that
                           each subject is what GitHub issues; repos this token can't read are reported, not failed.
                           --visibility asks GitHub (gh CLI) each repo's visibility, and fails for a repo that isn't
                           public, or that this token can't read, unless the comment above its line says who
                           cleared it ("cleared by ...").
  resolve OWNER/REPO       Print the repo's OIDC subject prefix, from GitHub (gh CLI).
  denied OWNER/REPO        Exit 1, with the reason, if the repo is in denied-repos.txt; otherwise exit 0.
  remove OWNER/REPO --file F
                           Rewrite allowed-repos.txt (or F) without the repo's line and the comment block right
                           above it. Exit 1 if the repo isn't listed.
  render                   Print the comma-separated GitHubSubjects value.
  params STACK_JSON        From `aws cloudformation describe-stacks` output, print the --parameters JSON for a change
                           set: GitHubSubjects from allowed-repos.txt, every other parameter UsePreviousValue.
  current STACK_JSON       Print the stack's current GitHubSubjects value.
  verify-change-set JSON   From `aws cloudformation describe-change-set` output, fail unless the only change is a
                           Modify of ReviewRole with no replacement, changing only AssumeRolePolicyDocument.

Exit status: 0 on success, 1 on a validation failure, 2 on a usage error.

For tests in a sandbox outside the org, ALLOWLIST_ORG and ALLOWLIST_ORG_ID override the org and its numeric ID.
The workflows here don't set them.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ORG = os.environ.get("ALLOWLIST_ORG", "ets-berkeley-edu")
ORG_ID = os.environ.get("ALLOWLIST_ORG_ID", "283538")
ALLOWLIST = Path(__file__).resolve().parent.parent / "allowed-repos.txt"
DENYLIST = Path(__file__).resolve().parent.parent / "denied-repos.txt"

NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
# repo:ORG/NAME (default subject) or repo:ORG@ORG_ID/NAME@REPO_ID (immutable subject).
SUBJECT_RE = re.compile(
    r"^repo:(?P<owner>[A-Za-z0-9-]+)(?:@(?P<owner_id>\d+))?/(?P<name>[A-Za-z0-9._-]+)(?:@(?P<repo_id>\d+))?$"
)

# IAM's default limit for a role trust policy is 2,048 characters (Ops can ask AWS to raise it to 4,096). IAM
# doesn't count whitespace. The skeleton is the template's trust policy without the subject list; the account
# number is a 12-digit stand-in.
TRUST_POLICY_LIMIT = 2048
TRUST_SKELETON = (
    '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Federated":'
    '"arn:aws:iam::000000000000:oidc-provider/token.actions.githubusercontent.com"},'
    '"Action":"sts:AssumeRoleWithWebIdentity","Condition":{"StringEquals":'
    '{"token.actions.githubusercontent.com:aud":"sts.amazonaws.com"},"StringLike":'
    '{"token.actions.githubusercontent.com:sub":[%s],'
    '"token.actions.githubusercontent.com:job_workflow_ref":'
    '"ets-berkeley-edu/claude-pr-review/.github/workflows/claude-review.yml@*"}}}]}'
)


class Entry:
    def __init__(self, line_no: int, repo: str, subject: str, note: str = ""):
        self.line_no = line_no
        self.repo = repo
        self.subject = subject
        self.note = note  # the comment lines right above the entry, joined; "" if none

    @property
    def name(self) -> str:
        return self.repo.split("/", 1)[1]


def fail(errors: list[str]) -> int:
    for e in errors:
        print(f"error: {e}", file=sys.stderr)
    return 1


def parse(path: Path) -> tuple[list[Entry], list[str]]:
    entries: list[Entry] = []
    errors: list[str] = []
    # The comment block right above an entry is its note. A block that starts on line 1 is the file's header.
    comment: list[str] = []
    comment_start = 0
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            comment = []
            continue
        if line.startswith("#"):
            if not comment:
                comment_start = n
            comment.append(line.lstrip("#").strip())
            continue
        note = " ".join(comment) if comment and comment_start != 1 else ""
        comment = []
        parts = line.split()
        if len(parts) != 2:
            errors.append(f"{path.name}:{n}: expected '<owner>/<name> <subject>', got {len(parts)} fields")
            continue
        entries.append(Entry(n, parts[0], parts[1], note))
    return entries, errors


# A repo that isn't public may hold data that must not go to Bedrock, so its note must say who cleared it.
CLEARED_RE = re.compile(r"\bcleared by\b", re.IGNORECASE)


def visibility(repo: str) -> str | None:
    """The repo's visibility (public, private or internal), or None if this token can't read it."""
    owner, _, name = repo.partition("/")
    data = gh_json([f"repos/{owner}/{name}"])
    return data.get("visibility") if data else None


def check_clearance(entries: list[Entry], path: Path) -> list[str]:
    """Every listed repo that isn't public (or that this token can't read) needs a note saying who cleared it."""
    errors: list[str] = []
    for e in entries:
        vis = visibility(e.repo)
        if vis == "public":
            continue
        if not CLEARED_RE.search(e.note):
            seen = f"is {vis}" if vis else "can't be read with this token, so it's treated as private"
            errors.append(
                f"{path.name}:{e.line_no}: {e.repo} {seen}. A repo that isn't public needs its data classification "
                "cleared for Bedrock, and the comment above its line must say who cleared it ('cleared by <name>, "
                "<date>'); see scripts/add-repo --private"
            )
        else:
            print(f"notice: {e.repo} {'is ' + vis if vis else 'is not readable'}; its note says who cleared it")
    return errors


class Denied:
    def __init__(self, line_no: int, repo: str, reason: str):
        self.line_no = line_no
        self.repo = repo
        self.reason = reason


def parse_denied(path: Path) -> tuple[dict[str, Denied], list[str]]:
    """One <owner>/<name> per line. The comment lines right above an entry are its reason."""
    denied: dict[str, Denied] = {}
    errors: list[str] = []
    if not path.is_file():
        return denied, [f"{path.name} is missing; it must exist, even with no repos in it"]
    comment: list[str] = []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            comment = []
            continue
        if line.startswith("#"):
            comment.append(line.lstrip("#").strip())
            continue
        owner, _, name = line.partition("/")
        if len(line.split()) != 1 or owner != ORG or not NAME_RE.match(name):
            errors.append(f"{path.name}:{n}: expected one {ORG}/<name> per line, got {line!r}")
        elif line.lower() in denied:
            errors.append(f"{path.name}:{n}: {line} is already on line {denied[line.lower()].line_no}")
        else:
            denied[line.lower()] = Denied(n, line, " ".join(comment) or "no reason given")
        comment = []
    return denied, errors


def validate(entries: list[Entry], path: Path = ALLOWLIST, denied: dict[str, Denied] | None = None) -> list[str]:
    errors: list[str] = []
    denied = denied or {}
    seen_repos: dict[str, int] = {}
    seen_subjects: dict[str, int] = {}
    for e in entries:
        where = f"{path.name}:{e.line_no}"
        owner, _, name = e.repo.partition("/")
        if owner != ORG or not NAME_RE.match(name):
            errors.append(f"{where}: repo must be {ORG}/<name>, got {e.repo!r}")
            continue
        if any(c in e.subject for c in "*?,"):
            errors.append(f"{where}: subject must not contain wildcards or commas: {e.subject!r}")
            continue
        m = SUBJECT_RE.match(e.subject)
        if not m:
            errors.append(f"{where}: subject {e.subject!r} isn't repo:{ORG}/<name> or repo:{ORG}@{ORG_ID}/<name>@<id>")
            continue
        if m["owner"] != ORG or (m["owner_id"] and m["owner_id"] != ORG_ID):
            errors.append(f"{where}: subject {e.subject!r} isn't for the {ORG} org")
        if m["name"].lower() != name.lower():
            errors.append(f"{where}: subject is for {m['name']!r}, but the line is for {name!r}")
        if bool(m["owner_id"]) != bool(m["repo_id"]):
            errors.append(f"{where}: subject {e.subject!r} mixes the default and immutable forms")
        key = e.repo.lower()
        if key in denied:
            d = denied[key]
            errors.append(
                f"{where}: {e.repo} is denied (denied-repos.txt:{d.line_no}: {d.reason}); remove it from {path.name}"
            )
        if key in seen_repos:
            errors.append(f"{where}: {e.repo} is already on line {seen_repos[key]}")
        seen_repos[key] = e.line_no
        if e.subject in seen_subjects:
            errors.append(f"{where}: subject already on line {seen_subjects[e.subject]}")
        seen_subjects[e.subject] = e.line_no
    if not entries:
        errors.append(f"{path.name} lists no repos; the stack needs at least one")
    return errors


def trust_policy_size(entries: list[Entry]) -> int:
    subs = ",".join(json.dumps(f"{e.subject}:pull_request") for e in entries)
    return len(TRUST_SKELETON % subs)


def gh_json(args: list[str]) -> dict | None:
    """Run gh api and return the JSON, or None if this token can't read it."""
    try:
        out = subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=True).stdout
    except FileNotFoundError:
        raise SystemExit("error: the gh CLI isn't installed")
    except subprocess.CalledProcessError:
        return None
    return json.loads(out)


def resolve(repo: str) -> str | None:
    owner, _, name = repo.partition("/")
    data = gh_json([f"repos/{owner}/{name}/actions/oidc/customization/sub"])
    if data is None:
        return None
    prefix = data.get("sub_claim_prefix")
    if prefix:
        return prefix
    if data.get("use_default", True):
        return f"repo:{owner}/{name}"
    # A custom subject template (include_claim_keys) without a prefix: this tool doesn't handle those.
    raise SystemExit(f"error: {repo} uses a custom OIDC subject template; add it by hand after checking its subject")


def cmd_resolve(args: argparse.Namespace) -> int:
    subject = resolve(args.repo)
    if subject is None:
        return fail([f"can't read {args.repo}'s OIDC settings with this token"])
    print(subject)
    return 0


def cmd_denied(args: argparse.Namespace) -> int:
    denied, errors = parse_denied(Path(args.denied))
    if errors:
        return fail(errors)
    d = denied.get(args.repo.lower())
    if d:
        return fail([f"{args.repo} is denied (denied-repos.txt:{d.line_no}: {d.reason})"])
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    path = Path(args.file)
    lines = path.read_text(encoding="utf-8").splitlines()
    entries, errors = parse(path)
    if errors:
        return fail(errors)
    match = [e for e in entries if e.repo.lower() == args.repo.lower()]
    if not match:
        return fail([f"{args.repo} isn't in {path.name}"])
    end = match[0].line_no  # 1-based line of the entry
    start = end
    while start > 1 and lines[start - 2].strip().startswith("#"):
        start -= 1
    # Don't take the file's header: only a comment block separated from the previous entry or header by a blank line
    # counts as the entry's own, and only if the line before that block is blank (or it's the first block).
    # A block that reaches line 1 is the file's header, not the entry's.
    if start == 1 or lines[start - 2].strip() != "":
        start = end
    del lines[start - 1:end]
    # Collapse the blank lines left behind.
    while start - 1 < len(lines) and start >= 2 and lines[start - 2].strip() == "" and lines[start - 1].strip() == "":
        del lines[start - 1]
    while lines and lines[-1].strip() == "":
        lines.pop()
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    path = Path(args.file)
    denied, errors = parse_denied(Path(args.denied))
    entries, more = parse(path)
    errors += more
    errors += validate(entries, path, denied)
    size = trust_policy_size(entries)
    if size > args.max_policy_chars:
        errors.append(
            f"the trust policy would be about {size} characters, over the {args.max_policy_chars} limit. Ask Ops to "
            "raise the IAM quota 'Role trust policy length' (to 4,096), then set the repository variable TRUST_MAX_POLICY_CHARS to 4096"
        )
    if errors:
        return fail(errors)
    if args.visibility:
        problems = check_clearance(entries, path)
        if problems:
            return fail(problems)
    if args.online:
        problems = []
        for e in entries:
            actual = resolve(e.repo)
            if actual is None:
                print(f"notice: can't read {e.repo}'s OIDC settings with this token; subject not checked")
            elif actual != e.subject:
                problems.append(f"{e.repo}: GitHub issues {actual!r}, the list has {e.subject!r}")
        if problems:
            return fail(problems)
    print(f"ok: {len(entries)} repos, trust policy about {size} of {args.max_policy_chars} characters")
    return 0


def load_entries_or_exit() -> list[Entry]:
    denied, errors = parse_denied(DENYLIST)
    entries, more = parse(ALLOWLIST)
    errors += more
    errors += validate(entries, ALLOWLIST, denied)
    if errors:
        raise SystemExit(fail(errors))
    return entries


def stack_params(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    stacks = data.get("Stacks") or []
    if len(stacks) != 1:
        raise SystemExit("error: expected exactly one stack in the describe-stacks output")
    return stacks[0].get("Parameters") or []


def cmd_render(_: argparse.Namespace) -> int:
    print(",".join(e.subject for e in load_entries_or_exit()))
    return 0


def cmd_current(args: argparse.Namespace) -> int:
    for p in stack_params(args.stack_json):
        if p["ParameterKey"] == "GitHubSubjects":
            print(p.get("ParameterValue", ""))
            return 0
    raise SystemExit("error: the stack has no GitHubSubjects parameter")


def cmd_params(args: argparse.Namespace) -> int:
    desired = ",".join(e.subject for e in load_entries_or_exit())
    out = []
    keys = [p["ParameterKey"] for p in stack_params(args.stack_json)]
    if "GitHubSubjects" not in keys:
        raise SystemExit("error: the stack has no GitHubSubjects parameter")
    for key in keys:
        if key == "GitHubSubjects":
            out.append({"ParameterKey": key, "ParameterValue": desired})
        else:
            out.append({"ParameterKey": key, "UsePreviousValue": True})
    print(json.dumps(out))
    return 0


def cmd_verify_change_set(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.change_set_json).read_text(encoding="utf-8"))
    changes = [c.get("ResourceChange", {}) for c in data.get("Changes") or []]
    summary = [(c.get("Action"), c.get("LogicalResourceId"), c.get("Replacement")) for c in changes]
    for s in summary:
        print("change: %s %s (replacement: %s)" % s)
    if summary != [("Modify", "ReviewRole", "False")]:
        return fail(["the change set must be exactly one Modify of ReviewRole with no replacement; not executing"])
    scopes = changes[0].get("Scope") or []
    if scopes != ["Properties"]:
        return fail([f"ReviewRole change scope is {scopes}, expected only Properties; not executing"])
    # Only the trust policy may change. The deployer has no IAM rights for anything else, so another property
    # change would fail anyway; this stops it before CloudFormation tries, and rolls back, and before the alert.
    targets = {d.get("Target", {}).get("Name") for d in changes[0].get("Details") or []}
    if targets != {"AssumeRolePolicyDocument"}:
        names = ", ".join(sorted(str(t) for t in targets)) or "none listed"
        return fail([f"ReviewRole properties changing: {names}; expected only AssumeRolePolicyDocument; not executing"])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check")
    p.add_argument("--online", action="store_true")
    p.add_argument("--visibility", action="store_true")
    p.add_argument(
        "--max-policy-chars", type=int, default=int(os.environ.get("TRUST_MAX_POLICY_CHARS") or TRUST_POLICY_LIMIT),
        help="default: $TRUST_MAX_POLICY_CHARS, else %(default)s",
    )
    p.add_argument("--file", default=str(ALLOWLIST))
    p.add_argument("--denied", default=str(DENYLIST))
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("denied")
    p.add_argument("repo")
    p.add_argument("--denied", default=str(DENYLIST))
    p.set_defaults(func=cmd_denied)
    p = sub.add_parser("remove")
    p.add_argument("repo")
    p.add_argument("--file", default=str(ALLOWLIST))
    p.set_defaults(func=cmd_remove)
    p = sub.add_parser("resolve")
    p.add_argument("repo")
    p.set_defaults(func=cmd_resolve)
    sub.add_parser("render").set_defaults(func=cmd_render)
    p = sub.add_parser("params")
    p.add_argument("stack_json")
    p.set_defaults(func=cmd_params)
    p = sub.add_parser("current")
    p.add_argument("stack_json")
    p.set_defaults(func=cmd_current)
    p = sub.add_parser("verify-change-set")
    p.add_argument("change_set_json")
    p.set_defaults(func=cmd_verify_change_set)
    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
