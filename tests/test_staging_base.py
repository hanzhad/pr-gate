import json
import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CORE_SH = ROOT / "lib" / "pr-gate-core.sh"
GATE_SH = ROOT / "bin" / "pr-gate.sh"


def run_core(bash_snippet: str) -> subprocess.CompletedProcess[str]:
    script = f'source "{CORE_SH}"\n{bash_snippet}'
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )


def make_exec(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class StagingBaseTests(unittest.TestCase):
    def test_validate_staging_base_rejects_protected_and_mismatch(self) -> None:
        bad_cases = [
            ("", "feat/integration", "main"),
            ("main", "main", "main"),
            ("origin/main", "main", "main"),
            ("refs/heads/master", "master", "main"),
            ("release/1.2", "release/1.2", "main"),
            ("develop", "develop", "develop"),
            ("feat/integration", "main", "main"),
            ("feat/integration", "feat/other", "main"),
            ("feat/integration", "", "main"),
        ]
        for req, actual, default_b in bad_cases:
            proc = run_core(f'validate_staging_base "{req}" "{actual}" "{default_b}"')
            self.assertEqual(proc.returncode, 1, msg=f"expected rc=1 for {(req, actual, default_b)}")
            self.assertTrue(proc.stdout.strip().startswith("1|ERROR|0|"), msg=proc.stdout)

        ok_proc = run_core('validate_staging_base "feat/integration" "feat/integration" "main"')
        self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stdout + ok_proc.stderr)
        self.assertEqual(ok_proc.stdout.strip(), "")

    def test_decide_pr_gate_staging_base_allows_workflows_codeowners_and_no_ci(self) -> None:
        pr_json = json.dumps({
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "files": [{"path": ".github/workflows/ci.yml"}, {"path": "deploy/run.sh"}],
            "changedFiles": 2,
            "files_complete": True,
            "labels": [],
            "reviews": [],
            "author": {"login": "contributor"},
            "body": "staging change",
        })
        proc = run_core(
            f"decide_pr_gate {json.dumps(pr_json)} settled_no_ci clean 0 '<unreadable:codeowners>' 1"
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "0|OK|0|gate passed (staging base)")

    def test_decide_pr_gate_staging_base_still_blocks_hard_gates(self) -> None:
        base_pr = {
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "files": [{"path": "src/app.py"}],
            "changedFiles": 1,
            "files_complete": True,
            "labels": [],
            "reviews": [],
            "author": {"login": "contributor"},
            "body": "ok",
        }

        cases = [
            (base_pr, "settled_no_ci", "clean", "<unreadable:files>", "5|NEEDS_OWNER|0|"),
            (base_pr, "settled_no_ci", "clean", "<unreadable:files-truncated>", "5|NEEDS_OWNER|0|"),
            (base_pr, "failed:lint", "clean", "", "3|FIX_CI|0|"),
            (base_pr, "pending", "clean", "", "2|WAIT_CI|0|"),
            (base_pr, "settled_no_ci", "wait_review", "", "2|WAIT_REVIEW|0|"),
            (base_pr, "settled_no_ci", "findings", "", "3|FIX_FINDINGS|0|"),
            ({**base_pr, "isDraft": True}, "settled_no_ci", "clean", "", "3|DRAFT|0|"),
            ({**base_pr, "mergeable": "CONFLICTING"}, "settled_no_ci", "clean", "", "3|FIX_CONFLICTS|0|"),
            (
                {**base_pr, "reviews": [{"author": {"login": "rev"}, "state": "CHANGES_REQUESTED"}]},
                "settled_no_ci",
                "clean",
                "",
                "3|FIX_FINDINGS|0|",
            ),
            (
                {**base_pr, "author": {"login": "bot-agent"}, "body": "no ledger"},
                "settled_no_ci",
                "clean",
                "",
                "4|NEEDS_META|0|",
            ),
        ]
        for pr_obj, ci_st, rev_st, prot, want_prefix in cases:
            proc = run_core(
                f"decide_pr_gate {json.dumps(json.dumps(pr_obj))} {ci_st} {rev_st} 0 {json.dumps(prot)} 1"
            )
            self.assertTrue(
                proc.stdout.strip().startswith(want_prefix),
                msg=f"want {want_prefix}, got {proc.stdout!r} for {(ci_st, rev_st, prot)}",
            )

    def test_cli_staging_base_merge_and_watch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = pathlib.Path(tmp)
            bin_dir = td / "bin"
            bin_dir.mkdir()
            gh_log = td / "gh.log"
            pr_file = td / "pr.json"
            projects_file = td / "projects.json"

            projects_file.write_text(
                json.dumps({"projects": {"acme/webapp": {"paused": False, "enabled": True}}}),
                encoding="utf-8",
            )

            gh_stub = f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "{gh_log}"
cmd="$*"
if [[ "$cmd" == *"pr view"* ]]; then
  cat "{pr_file}"
elif [[ "$cmd" == *"pr merge"* ]]; then
  if [[ "$cmd" == *"--admin"* ]]; then
    echo "ERROR: --admin must not be called in staging mode" >&2
    exit 99
  fi
  if [[ "${{STUB_MERGE_FAIL:-0}}" == "1" ]]; then
    exit 1
  fi
  exit 0
elif [[ "$cmd" == *"actions/runs"* ]]; then
  echo '{{"total_count":0,"workflow_runs":[]}}'
elif [[ "$cmd" == *"commits/"*"/status"* ]]; then
  echo '{{"state":"pending","statuses":[]}}'
elif [[ "$cmd" == *"/reviews"* ]]; then
  echo '[{{"commit_id":"head123","body":"**No findings.**\\n\\n---\\n_Automated review. Not an approval._","user":{{"login":"auto-review"}},"state":"COMMENTED"}}]'
elif [[ "$cmd" == *"actions/variables/CI_RUNNER"* ]]; then
  echo '{{"name":"CI_RUNNER","value":"0"}}'
elif [[ "$cmd" == *"repos/acme/webapp"* ]]; then
  echo "main"
else
  echo "{{}}"
fi
"""
            make_exec(bin_dir / "gh", gh_stub)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env["AUTO_REVIEW_PROJECTS_FILE"] = str(projects_file)
            env["PR_GATE_DOCKER_AVAILABLE"] = "0"
            env["PR_GATE_POLL_INTERVAL"] = "1"
            env["PR_GATE_HEAD_POLL_INTERVAL"] = "999"

            pr_base_main = {
                "state": "OPEN",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "labels": [],
                "files": [{"path": ".github/workflows/ci.yml"}],
                "changedFiles": 1,
                "reviews": [],
                "headRefName": "feat/sub",
                "headRefOid": "head123",
                "baseRefName": "main",
                "author": {"login": "contributor"},
                "body": "sub pr",
            }
            pr_file.write_text(json.dumps(pr_base_main), encoding="utf-8")

            # Reject protected --staging-base and mismatched baseRefName
            for flag_base in ("main", "release/1.0", "feat/integration"):
                p = subprocess.run(
                    ["bash", str(GATE_SH), "10", "--repo", "acme/webapp", "--staging-base", flag_base],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(p.returncode, 1, msg=p.stdout + p.stderr)
                self.assertTrue(p.stdout.strip().startswith("1|ERROR|0|"), msg=p.stdout)

            # Matching staging base + workflows + settled_no_ci -> 0|OK|0 and merges without --admin
            pr_staging = {**pr_base_main, "baseRefName": "feat/integration"}
            pr_file.write_text(json.dumps(pr_staging), encoding="utf-8")
            gh_log.write_text("", encoding="utf-8")

            p_merge = subprocess.run(
                ["bash", str(GATE_SH), "10", "--repo", "acme/webapp", "--staging-base", "feat/integration", "--merge"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_merge.returncode, 0, msg=p_merge.stdout + p_merge.stderr)
            self.assertEqual(p_merge.stdout.strip(), "0|OK|0|gate passed (staging base)")
            log_text = gh_log.read_text(encoding="utf-8")
            self.assertIn("pr merge 10 --repo acme/webapp --squash --match-head-commit head123", log_text)
            self.assertNotIn("--admin", log_text)

            # Merge failure under --staging-base must NOT call --admin and must exit 1
            gh_log.write_text("", encoding="utf-8")
            fail_env = {**env, "STUB_MERGE_FAIL": "1"}
            p_fail = subprocess.run(
                ["bash", str(GATE_SH), "10", "--repo", "acme/webapp", "--staging-base", "feat/integration", "--merge"],
                env=fail_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_fail.returncode, 1, msg=p_fail.stdout + p_fail.stderr)
            self.assertNotIn("--admin", gh_log.read_text(encoding="utf-8"))

            # --watch with settled_no_ci + workflows exits 0 immediately without 60s registration stall
            p_watch = subprocess.run(
                ["bash", str(GATE_SH), "10", "--repo", "acme/webapp", "--staging-base", "feat/integration", "--watch"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(p_watch.returncode, 0, msg=p_watch.stdout + p_watch.stderr)
            self.assertIn("0|OK|0|gate passed (staging base)", p_watch.stdout)


if __name__ == "__main__":
    unittest.main()
