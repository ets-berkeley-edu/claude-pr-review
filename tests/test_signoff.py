"""Tests for the private-repo sign-off step in .github/workflows/claude-review.yml.

They run the step's own script, taken from the workflow file, with a stand-in for `gh`. Needs bash and jq.
Run: python3 -m unittest discover -s tests
"""
import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/claude-review.yml"
HEAD, OLD = "a" * 40, "b" * 40
REVIEWED, BEFORE, AFTER, LATER = (f"2027-01-05T1{h}:00:00Z" for h in (1, 0, 2, 3))


def signoff_step():
    text = WORKFLOW.read_text()
    step = text.split("- name: Check for a sign-off approver's review\n", 1)[1]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1])
    return script, re.search(r"SIGNOFF_APPROVERS: (.+)", step).group(1)


def review(who, state="APPROVED", sha=HEAD, at=AFTER):
    return {"user": {"login": who} if who else None, "state": state, "commit_id": sha, "submitted_at": at}


class SignoffTest(unittest.TestCase):
    def run_step(self, *pages, gh_exit=0, **env):
        script, approvers = signoff_step()
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "reviews.json").write_text(json.dumps(list(pages)))
            gh = Path(tmp, "gh")
            gh.write_text(f'#!/bin/sh\ncat "{tmp}/reviews.json"\nexit {gh_exit}\n')
            gh.chmod(0o755)
            # As Actions runs a step with no shell set: bash -e, without pipefail.
            return subprocess.run(
                ["bash", "-e", "-c", script], capture_output=True, text=True,
                env={"PATH": f"{tmp}:{os.environ['PATH']}", "SIGNOFF_APPROVERS": approvers, "GH_REPO": "o/r", "PR": "1",
                     "HEAD_SHA": HEAD, "AUTHOR": "lkvoong", "ACTOR": "lkvoong", "REVIEWED_AT": REVIEWED, **env})

    def assert_passes(self, *pages, **kw):
        r = self.run_step(*pages, **kw)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def assert_blocked(self, *pages, **kw):
        r = self.run_step(*pages, **kw)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("approved by", r.stdout)
        return r

    def test_named_approver_passes(self):
        self.assert_passes([review("felder")])

    def test_pilot_test_account_passes(self):
        self.assert_passes([review("remillet-oss")], AUTHOR="remillet", ACTOR="remillet")

    def test_login_case_is_ignored(self):
        self.assert_passes([review("Felder")])

    def test_no_reviews(self):
        self.assertIn("::error::Claude found", self.assert_blocked([]).stdout)

    def test_not_on_the_list(self):
        self.assert_blocked([review("mlincoln"), review("pauline2k"), review("")])

    def test_author_cannot_sign_off(self):
        self.assert_blocked([review("felder")], AUTHOR="Felder")

    def test_whoever_pushed_cannot_sign_off(self):
        self.assert_blocked([review("felder")], ACTOR="Felder")

    def test_older_commit(self):
        self.assert_blocked([review("felder", sha=OLD)])

    def test_before_the_review_finished(self):
        self.assert_blocked([review("felder", at=BEFORE)])

    def test_dismissed(self):
        self.assert_blocked([review("felder", "DISMISSED")])

    def test_changed_their_mind(self):
        self.assert_blocked([review("felder"), review("felder", "CHANGES_REQUESTED", at=LATER)])
        self.assert_passes([review("felder", "CHANGES_REQUESTED"), review("felder", at=LATER)])

    def test_a_later_comment_keeps_the_approval(self):
        self.assert_passes([review("felder"), review("felder", "COMMENTED", at=LATER)])

    def test_comment_only(self):
        self.assert_blocked([review("felder", "COMMENTED")])

    def test_approval_on_a_later_page(self):
        self.assert_passes([review("mlincoln", "COMMENTED")] * 100, [review("dg-ucb")])

    def test_reviews_cannot_be_read(self):
        self.assert_blocked([review("felder")], gh_exit=1)

    def test_unexpected_answer(self):
        self.assert_blocked({"message": "Not Found"})

    def test_missing_review_time_or_commit(self):
        self.assert_blocked([review("felder")], REVIEWED_AT="")
        self.assert_blocked([review("felder")], HEAD_SHA="")


if __name__ == "__main__":
    unittest.main()
