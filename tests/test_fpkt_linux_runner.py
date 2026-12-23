"""Run the actual Bash entry points against a disposable repo and fake collector."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BASH = (shutil.which("bash") if os.name != "nt" else
        shutil.which("bash", path=r"C:\Program Files\Git\bin"))


@unittest.skipUnless(BASH, "Bash required")
class LinuxRunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo with spaces"
        (self.root / "schedule").mkdir(parents=True)
        (self.root / "fpkt_api").mkdir()
        for path in (ROOT / "schedule").glob("fpkt_api_run_*.sh"):
            shutil.copyfile(path, self.root / "schedule" / path.name)
        self.api = self.root.parent / "siel_logs/api"
        self.api.mkdir(parents=True)
        for name in ("main_har.txt", "detail_curl.txt", "review_curl.txt"):
            (self.api / name).write_text("fixture")
        self.calls = self.root / "calls"
        self.stub("bin/git", 'echo "git $*" >> calls')
        if not shutil.which("flock") or os.name == "nt":
            self.stub("bin/flock", '[[ -e /dev/fd/9 ]] || [[ -n "$MSYSTEM" ]]')
        self.stub(".venv/bin/python", r'''
echo "$*" >> calls
if [[ $1 == fpkt_api/check_capture.py ]]; then exit "${CAPTURE_STATUS:-0}"; fi
if [[ $1 != -u ]]; then exit 0; fi
[[ $TZ == Asia/Kolkata ]] || exit 11
case "$4" in
    tv) exit "${TV_STATUS:-0}" ;;
    ref) exit "${REF_STATUS:-0}" ;;
    hhp) if [[ -e retry_once ]]; then mv retry_once retried; exit 1; fi ;;
esac
''')

    def stub(self, name, body):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/usr/bin/env bash\n" + body + "\n", newline="\n")
        path.chmod(0o700)

    def invoke(self, product="all", mode="check", code=0, **env):
        self.calls.write_text("")
        base = {k: v for k, v in os.environ.items() if not k.startswith(("FPKT_", "_FPKT_"))}
        result = subprocess.run(
            [BASH, "-c", 'export PATH="$PWD/repo with spaces/bin:$PATH"; exec bash "$@"',
             "test", f"repo with spaces/schedule/fpkt_api_run_{product}.sh", mode],
            cwd=self.root.parent, env={**base, **env}, timeout=30,
            capture_output=True, text=True, errors="replace",
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertFalse(any("--email" in c for c in calls))
        self.assertLessEqual(calls.count("git pull --ff-only"), 1)
        return [c for c in calls if c.startswith("-u ")]

    def test_check_failure_and_invalid_arguments_do_not_collect(self):
        self.assertFalse(self.invoke())
        self.assertFalse(self.invoke(CAPTURE_STATUS="1", code=86))
        self.assertFalse(self.invoke(mode="bogus", code=2))
        self.assertFalse(self.invoke(mode="insert", FPKT_PRODUCTS="tv tv", code=2))
        (self.api / "review_curl.txt").unlink()
        self.assertFalse(self.invoke(mode="insert", code=4))

    def test_single_product_modes_and_no_email(self):
        for p in ("tv", "hhp", "ref", "ldy"):
            call, = self.invoke(p, "no-db", FPKT_MAIN_TARGET="25", FPKT_SKIP_GIT_PULL="1")
            self.assertIn("--product " + p, call)
            self.assertIn("--main-target 25", call)
            self.assertNotIn("--db-", call)
            self.assertNotIn("git pull", self.calls.read_text())
        call, = self.invoke("tv", "dry-run", FPKT_EMAIL_REPORT="1")
        self.assertIn("--db-insert --db-dry-run", call)
        self.assertNotIn("--real-batch-id", call)

    def test_default_insert_runs_tv_ref_ldy_in_order(self):
        calls = self.invoke(mode="insert")
        self.assertEqual([c.split()[3] for c in calls], ["tv", "ref", "ldy"])
        self.assertIn("--products tv ref ldy --apply", self.calls.read_text())
        for call in calls:
            self.assertIn("--db-insert --real-batch-id", call)
            self.assertIn("--main-target 300 --bsr-target 100", call)
            self.assertNotIn("--db-dry-run", call)

    def test_retry_only_recoverable_failures_and_protect_pending_files(self):
        (self.root / "retry_once").touch()
        (self.root / "fpkt_api/.db_pending_ref.json").touch()
        calls = self.invoke(mode="insert", code=87, TV_STATUS="86", REF_STATUS="87",
                            FPKT_PRODUCTS="tv hhp ref ldy", FPKT_EMAIL_REPORT="1")
        self.assertEqual([c.split()[3] for c in calls], ["tv", "hhp", "ref", "ldy", "hhp"])
        self.assertIn("git pull --ff-only", self.calls.read_text())
        self.assertNotIn("cleanup_crawler_artifacts", self.calls.read_text())
        for call in calls:
            self.assertIn("--db-insert --real-batch-id", call)
            self.assertIn("--main-target 300 --bsr-target 100", call)
            self.assertIn("--max-detail 0", call)
            self.assertIn("--review-short-max-pages 5", call)

    def test_success_after_retry_and_shared_lock(self):
        (self.root / "retry_once").touch()
        calls = self.invoke("hhp", "no-db")
        self.assertEqual(len(calls), 2)
        self.assertIn("cleanup_crawler_artifacts.py --scope fpkt --products hhp", self.calls.read_text())
        self.stub("bin/flock", "exit 1")
        self.assertFalse(self.invoke("tv", "insert", code=3))
