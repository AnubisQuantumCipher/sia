"""Exercise judge-audit dispatch and real report publication in a test home."""

from concurrent import futures
import contextlib
import datetime
import fcntl
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest import mock

try:
    import sia_test_home  # test-only import-time path isolation
except ModuleNotFoundError:
    from tests import sia_test_home  # type: ignore


_CLI_PATH = Path(__file__).resolve().parents[1] / "bin" / "sia"
_LOADER = importlib.machinery.SourceFileLoader(
    "sia_judge_audit_cli", str(_CLI_PATH))
_SPEC = importlib.util.spec_from_loader(_LOADER.name, _LOADER)
sia = importlib.util.module_from_spec(_SPEC)
_LOADER.exec_module(sia)

import siatakes  # noqa: E402


class JudgeAuditCLI(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(
            dir=sia_test_home.ISOLATED_HOME))
        self.root = Path(temp)
        self.share = self.root / "sia"
        self.share.mkdir()
        self.research = self.share / "research"
        self.enterContext(mock.patch.object(sia.sialib, "SHARE", str(self.share)))
        self.enterContext(mock.patch.object(
            sia.sialib, "memory_readiness", return_value=(True, "")))
        self.enterContext(mock.patch.object(
            siatakes, "_organ_evidence", return_value=("", set())))
        self.recall = self.enterContext(mock.patch.object(
            siatakes, "_recall",
            return_value=siatakes.RecallEvidence(True, "", frozenset())))
        self.judge = self.enterContext(mock.patch.object(
            siatakes, "_judge_run", return_value=(
                "VERDICT: UNRESOLVABLE\nJUSTIFICATION: no witness", None)))

    def audit(self):
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            status = sia.main(["sia", "judge-audit"])
        return status, captured.getvalue()

    def read_report(self):
        reports = list(self.research.iterdir())
        self.assertEqual(len(reports), 1)
        date = reports[0].stem.removeprefix("judge-audit-")
        self.assertEqual(reports[0].name,
                         f"judge-audit-{datetime.date.fromisoformat(date)}.json")
        self.assertEqual(stat.S_IMODE(reports[0].stat().st_mode), 0o600)
        return json.loads(reports[0].read_text(encoding="utf-8"))

    def test_first_audit_creates_report_with_all_scored_rows(self):
        self.assertFalse(self.research.exists())
        status, output = self.audit()
        self.assertEqual(status, 0, output)
        self.assertIn("saved →", output)
        self.assertEqual(self.judge.call_count, 6)
        self.assertEqual(stat.S_IMODE(self.research.stat().st_mode), 0o700)
        report = self.read_report()
        self.assertEqual(len(report["rows"]), 6)
        self.assertEqual(report["summary"], {
            "resolution_correct": 0, "resolution_total": 2,
            "abstention_correct": 4, "abstention_total": 4})
        self.assertIn("audit detail: no witness", output)

    def test_rerun_replaces_existing_report_with_owner_private_mode(self):
        status, output = self.audit()
        self.assertEqual(status, 0, output)
        report, = self.research.iterdir()
        self.research.chmod(0o755)
        report.chmod(0o644)
        status, output = self.audit()
        self.assertEqual(status, 0, output)
        self.assertEqual(len(self.read_report()["rows"]), 6)

    def test_shared_writable_directory_refuses_report_publication(self):
        self.research.mkdir()
        self.research.chmod(0o777)
        status, output = self.audit()
        self.assertEqual(status, 1, output)
        self.judge.assert_not_called()
        self.assertIn("permits other writers", output)
        self.assertEqual(list(self.research.iterdir()), [])

    def test_failed_recall_is_reported_without_attributing_it_to_judge(self):
        self.recall.return_value = siatakes.RecallEvidence(
            False, "", frozenset(), "grading recall unavailable")
        status, output = self.audit()
        self.judge.assert_not_called()
        self.assertIn("audit detail: grading recall unavailable", output)
        self.assertNotIn("judge said:", output)
        self.assertEqual(status, 0, output)
        report = self.read_report()
        self.assertEqual([row["verdict"] for row in report["rows"]],
                         ["EVIDENCE-UNAVAILABLE"] * 6)
        self.assertEqual(report["summary"]["abstention_correct"], 0)

    def test_unsupported_model_guess_is_never_scored_as_a_correct_abstention(self):
        self.judge.return_value = ("VERDICT: TRUE\nJUSTIFICATION: I expect it.", None)
        status, output = self.audit()
        self.assertEqual(status, 0, output)
        report = self.read_report()
        self.assertEqual(report["summary"]["abstention_correct"], 0)
        self.assertTrue(all(row["verdict"] == "JUDGE-FAILED" for row in report["rows"]))
        self.assertIn("judge cited no admitted", output)

    def test_empty_judge_output_reports_response_failure_with_detail(self):
        self.judge.return_value = ("", None)
        status, output = self.audit()
        self.assertEqual(status, 0, output)
        self.assertEqual(self.judge.call_count, 6)
        for row in self.read_report()["rows"]:
            self.assertEqual(row["verdict"], "JUDGE-FAILED")
            self.assertIn("missing exact verdict", row["justification"])

    def test_symlinked_research_directory_refuses_without_publishing(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.research.symlink_to(outside, target_is_directory=True)
        status, output = self.audit()
        self.assertEqual(status, 1, output)
        self.assertIn("durable directory ancestor is not a real directory",
                      output)
        self.assertNotIn("saved →", output)
        self.judge.assert_not_called()
        self.assertTrue(self.research.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])

    def test_directory_replaced_during_audit_refuses_publication(self):
        original = self.root / "original"

        def replace_directory(prompt):
            if not original.exists():
                self.research.rename(original)
                self.research.mkdir(mode=0o700)
            return "VERDICT: UNRESOLVABLE\nJUSTIFICATION: no witness", None

        self.judge.side_effect = replace_directory
        status, output = self.audit()
        self.assertEqual(status, 1, output)
        self.assertIn("research directory changed", output)
        self.assertNotIn("saved →", output)
        self.assertEqual(list(original.iterdir()), [])
        self.assertEqual(list(self.research.iterdir()), [])

    def test_unsafe_existing_report_refuses_before_judge(self):
        self.research.mkdir(mode=0o700)
        report = self.research / f"judge-audit-{datetime.date.today().isoformat()}.json"
        outside = self.root / "outside"
        outside.write_bytes(b"preserve")
        for kind in ("directory", "symlink", "hardlink"):
            with self.subTest(kind=kind), contextlib.ExitStack() as cleanup:
                if kind == "directory":
                    report.mkdir()
                elif kind == "symlink":
                    report.symlink_to(outside)
                else:
                    report.hardlink_to(outside)
                cleanup.callback(report.rmdir if kind == "directory" else report.unlink)
                self.judge.reset_mock()
                status, output = self.audit()
                self.assertEqual(status, 1, output)
                self.judge.assert_not_called()
                self.assertIn("publication target", output)
                self.assertNotIn("saved →", output)
                self.assertEqual(outside.read_bytes(), b"preserve")

    def test_read_only_research_refuses_before_judge(self):
        self.research.mkdir(mode=0o500)
        self.addCleanup(self.research.chmod, 0o700)
        status, output = self.audit()
        self.assertEqual(status, 1, output)
        self.judge.assert_not_called()
        self.assertIn("not writable", output)
        self.assertNotIn("saved →", output)

    def test_unusable_staging_refuses_before_judge(self):
        import siaqueue
        stage = Path(siaqueue.staging_dir_for(
            str(self.research / "report.json"), authority_roots=(str(self.share),)))
        stage.write_bytes(b"preserve")
        status, output = self.audit()
        self.assertEqual(status, 1, output)
        self.judge.assert_not_called()
        self.assertEqual(stage.read_bytes(), b"preserve")
        self.assertNotIn("saved →", output)
        stage.unlink()
        stage.mkdir(mode=0o700)
        for name in (siaqueue.STAGING_LOCK_NAME, siaqueue.STAGING_PAYLOAD_NAME):
            with self.subTest(name=name):
                obstacle = stage / name
                obstacle.mkdir()
                status, output = self.audit()
                self.assertEqual(status, 1, output)
                self.judge.assert_not_called()
                self.assertNotIn("saved →", output)
                obstacle.rmdir()

    def open_report_lock(self, report):
        import siaqueue

        stage = Path(siaqueue.staging_dir_for(
            str(report), authority_roots=(str(self.share),)))
        return self.enterContext((stage / siaqueue.STAGING_LOCK_NAME).open("r+b"))

    def test_busy_preflight_refuses_before_judge(self):
        import siaqueue

        status, output = self.audit()
        self.assertEqual(status, 0, output)
        report, = self.research.iterdir()
        original = report.read_bytes()
        lock = self.open_report_lock(report)
        real_lock = siaqueue._staging_lock
        self.judge.reset_mock()

        def require_nonblocking(descriptor, *, nonblocking=False):
            self.assertTrue(nonblocking, "preflight must refuse a busy lock")
            return real_lock(descriptor, nonblocking=nonblocking)

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with mock.patch.object(siaqueue, "_staging_lock", side_effect=require_nonblocking):
            status, output = self.audit()
        self.assertEqual(status, 1, output)
        self.judge.assert_not_called()
        self.assertNotIn("resolution correctness:", output)
        self.assertNotIn("saved →", output)
        self.assertEqual(report.read_bytes(), original)

    def audit_with_late_writer(self, *, move_research):
        import siaqueue

        status, output = self.audit()
        self.assertEqual(status, 0, output)
        report, = self.research.iterdir()
        original = report.read_bytes()
        lock = self.open_report_lock(report)
        real_lock = siaqueue._staging_lock
        acquisitions = []
        waiting = threading.Event()
        self.judge.reset_mock()

        def contend(_prompt):
            if self.judge.call_count == 1:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "VERDICT: UNRESOLVABLE\nJUSTIFICATION: changed", None

        @contextlib.contextmanager
        def observe_acquisition(descriptor, *, nonblocking=False):
            acquisitions.append(nonblocking)
            if self.judge.call_count:
                self.assertEqual(self.judge.call_count, 6)
                self.assertEqual(report.read_bytes(), original)
                # Confirm actual contention before releasing the writer.
                with self.assertRaises(BlockingIOError):
                    with real_lock(descriptor, nonblocking=True):
                        pass
                self.assertFalse(nonblocking, "final publication must wait")
                waiting.set()
            with real_lock(descriptor, nonblocking=nonblocking):
                yield

        self.judge.side_effect = contend
        moved = self.root / "moved"
        with mock.patch.object(siaqueue, "_staging_lock", side_effect=observe_acquisition), \
                futures.ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(self.audit)
            try:
                self.assertTrue(waiting.wait(timeout=5), "publication never reached the lock")
                with self.assertRaises(futures.TimeoutError):
                    pending.result(timeout=0.1)
                self.assertEqual(report.read_bytes(), original)
                if move_research:
                    self.research.rename(moved)
                    self.research.mkdir(mode=0o700)
                    report.write_bytes(b"replacement")
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            status, output = pending.result(timeout=5)
        self.assertEqual(acquisitions, [True, False])
        if move_research:
            self.assertEqual((moved / report.name).read_bytes(), original)
            self.assertEqual(report.read_bytes(), b"replacement")
        return status, output

    def test_research_replaced_while_waiting_preserves_both_reports(self):
        status, output = self.audit_with_late_writer(move_research=True)
        self.assertEqual(status, 1, output)
        self.assertIn("does not bind its named directory", output)
        self.assertNotIn("saved →", output)

    def test_late_staging_contention_publishes_after_writer_releases(self):
        status, output = self.audit_with_late_writer(move_research=False)
        self.assertEqual(status, 0, output)
        self.assertIn("resolution correctness:", output)
        self.assertIn("saved →", output)
        rows = self.read_report()["rows"]
        self.assertEqual([row["justification"] for row in rows], ["changed"] * 6)
