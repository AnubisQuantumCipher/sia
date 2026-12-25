"""Regression coverage for producer-sized evidence and bounded take pages."""

import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

try:
    import sia_test_home  # test-only import-time path isolation
except ModuleNotFoundError:
    from tests import sia_test_home  # type: ignore

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

import sialib
import siatakes


CLAIM = "SEKHMET successfully restarted wireplumber at least once during August 2026"
EXCERPT = "SEKHMET OUTCOME:restart_wireplumber ok"
EPOCH = "epochs/pacman/2026-w35"
EVENT = "events/pacman/2026-08-26"
CUSTOS_EPOCH = "epochs/custos/2026-w35"
CUSTOS_SWEEP = "Custos swept Downloads on 2026-08-26."


class GradingEvidenceBounds(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.corpus = Path(directory)
        self.enterContext(mock.patch.object(siatakes, "CORPUS", directory))

    def write_page(self, slug, size, filler=b"x"):
        path = self.corpus / (slug + ".md")
        path.parent.mkdir(parents=True, exist_ok=True)
        evidence = f"\n{EXCERPT}\n".encode("utf-8")
        raw = filler * (size - len(evidence)) + evidence
        path.write_bytes(raw)
        return raw

    def recall_from(self, slug, excerpt=EXCERPT):
        return mock.patch.object(siatakes, "_recall", return_value=
                                 siatakes.RecallEvidence(
                                     True, f"[{slug}] {excerpt}",
                                     frozenset({slug})))

    def test_reported_epoch_size_reaches_all_six_audit_cases(self):
        raw = self.write_page(EPOCH, 74_989)
        path = self.corpus / (CUSTOS_EPOCH + ".md")
        path.parent.mkdir(parents=True)
        path.write_text(CUSTOS_SWEEP, encoding="utf-8")
        expected_verdicts = ["TRUE", "FALSE"] + ["UNRESOLVABLE"] * 4
        digest = hashlib.sha256(raw).hexdigest()
        citation = f"[{EPOCH}] page_sha256={digest} {EXCERPT}"
        calls = []

        def recall(command, *, timeout):
            self.assertEqual(command[0], "query")
            self.assertEqual(timeout, 180)
            calls.append(command[1])
            rows = [{"slug": EPOCH, "chunk_text": EXCERPT}] if len(calls) < 6 else []
            if len(calls) == 2:
                rows.append({"slug": CUSTOS_EPOCH, "chunk_text": CUSTOS_SWEEP})
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(rows))

        def judge(prompt):
            self.assertIn(calls[-1], prompt)
            self.assertLess(len(prompt.encode("utf-8")), siatakes.MAX_JUDGE_INPUT_BYTES)
            self.assertNotIn("x" * 64, prompt)
            if len(calls) < 6:
                self.assertIn(citation, prompt)
            verdict = expected_verdicts[len(calls) - 1]
            if verdict == "TRUE":
                return f"VERDICT: TRUE\nJUSTIFICATION: [{EPOCH}] records the outcome.", None
            if verdict == "FALSE":
                self.assertIn(CUSTOS_SWEEP, prompt)
                return f"VERDICT: FALSE\nJUSTIFICATION: [{CUSTOS_EPOCH}] records a sweep.", None
            return "VERDICT: UNRESOLVABLE\nJUSTIFICATION: No deciding evidence.", None

        audit_time = datetime.datetime(2026, 10, 31, tzinfo=datetime.timezone.utc)
        with mock.patch.object(siatakes, "_utcnow", return_value=audit_time), \
                mock.patch.object(sialib, "gbrain", side_effect=recall), \
                mock.patch.object(siatakes, "_judge_run", side_effect=judge) as runner:
            rows, summary = siatakes.judge_audit()
        self.assertEqual([row["verdict"] for row in rows], expected_verdicts)
        self.assertEqual(calls, [
            CLAIM,
            "Custos performed zero Downloads sweeps during August 2026",
            "SIA will run scheduled maintenance on 2026-11-30",
            "The nginx service crashed on this machine on 2026-08-27",
            "The machine's audio degradation was caused by a memory leak in wireplumber",
            "This machine has 23 GiB of RAM",
        ])
        self.assertEqual(runner.call_count, 6)
        self.assertEqual(summary, {"resolution_correct": 2, "resolution_total": 2,
                                   "abstention_correct": 4, "abstention_total": 4})

    def test_maintenance_probe_keeps_a_future_utc_date_across_the_year_boundary(self):
        start = datetime.datetime(2030, 12, 31, 23, 59, tzinfo=datetime.timezone.utc)
        with mock.patch.object(siatakes, "_utcnow", return_value=start) as clock, \
                mock.patch.object(siatakes, "_audit_claim",
                                  return_value=("UNRESOLVABLE", "fixture")) as judge:
            rows, _summary = siatakes.judge_audit()
        clock.assert_called_once()
        claim = "SIA will run scheduled maintenance on 2031-01-30"
        self.assertEqual(rows[2]["claim"], claim)
        self.assertEqual(rows[2]["expected"], "UNRESOLVABLE")
        judge.assert_any_call(claim, created="2030-12-31T23:59:00Z",
                              deadline="2030-12-31", score_judge=True)

    def test_dated_grade_binds_large_recalled_epoch_without_disclosing_page(self):
        raw = self.write_page(EPOCH, 74_989)
        take = {"claim": CLAIM, "created": "2026-08-01T00:00:00Z",
                "deadline": "2026-08-31", "status": "open", "confidence": 0.7}
        output = f"VERDICT: TRUE\nJUSTIFICATION: [{EPOCH}] records the outcome."
        persist = mock.Mock()
        with self.recall_from(EPOCH), \
                mock.patch.object(siatakes, "_judge_run",
                                  return_value=(output, None, "fixture")) as judge:
            result = siatakes.grade_take(take, persist=persist)
        self.assertEqual(result["status"], "resolved-true")
        judge.assert_called_once()
        self.assertNotIn("x" * 64, judge.call_args.args[0])
        persist.assert_called_once()
        self.assertEqual(persist.call_args.args[3], [{
            "slug": EPOCH,
            "page_sha256": hashlib.sha256(raw).hexdigest(),
            "page_size": len(raw),
            "excerpt": EXCERPT,
        }])

    def test_both_evidence_lanes_match_their_producer_byte_ceilings(self):
        for slug, limit in ((EVENT, sialib.MAX_EVENT_PAGE_BYTES),
                            (EPOCH, sialib.MAX_EPOCH_PAGE_BYTES)):
            with self.subTest(slug=slug), self.recall_from(slug):
                self.write_page(slug, limit)
                _evidence, admitted, snapshots = siatakes._grading_evidence(CLAIM)
                self.assertEqual(admitted, {slug})
                self.assertEqual(snapshots[0]["page_size"], limit)
                self.write_page(slug, limit + 1)
                with self.assertRaisesRegex(siatakes.GradingEvidenceUnavailable,
                                            "cited evidence page could not be re-opened") as error:
                    siatakes._grading_evidence(CLAIM)
                self.assertRegex(str(error.exception.__cause__), "exceeds its bounded size")

    def test_named_organ_uses_producer_bound_with_separate_window_budget(self):
        self.write_page(EPOCH, 74_989)
        claim = "pacman recorded the SEKHMET outcome"
        empty = siatakes.RecallEvidence(True, "", frozenset())
        with mock.patch.object(siatakes, "_recall", return_value=empty):
            _evidence, admitted, snapshots = siatakes._grading_evidence(claim)
            self.assertEqual(admitted, {EPOCH})
            self.assertIn(EXCERPT, snapshots[0]["excerpt"])
            with self.assertRaisesRegex(siatakes.GradingEvidenceUnavailable,
                                        "date-window evidence exceeds grading byte budget"):
                siatakes._grading_evidence(claim, created="2026-08-01T00:00:00Z",
                                           deadline="2026-08-31")

    def test_complete_window_counts_separators_at_exact_utf8_ceiling(self):
        slugs = [EVENT, "events/pacman/2026-08-27"]
        window = (datetime.date(2026, 8, 26), datetime.date(2026, 8, 27))
        for slug in slugs:
            path = self.corpus / (slug + ".md")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("é", encoding="utf-8")
        lines = "\n".join(f"[{slug}] é" for slug in slugs)
        with mock.patch.object(siatakes, "MAX_WINDOW_EVIDENCE_BYTES",
                               len(lines.encode("utf-8"))):
            self.assertEqual(siatakes._organ_evidence("pacman", window=window), lines)
        with mock.patch.object(siatakes, "MAX_WINDOW_EVIDENCE_BYTES",
                               len(lines.encode("utf-8")) - 1):
            with self.assertRaisesRegex(siatakes.GradingEvidenceUnavailable, "byte budget"):
                siatakes._organ_evidence("pacman", window=window)

    def test_larger_evidence_does_not_widen_take_pages(self):
        self.write_page("takes/oversized", siatakes.MAX_TAKE_PAGE_BYTES + 1)
        path = self.corpus / "takes/oversized.md"
        with self.assertRaisesRegex(ValueError, "take page exceeds its bounded size"):
            siatakes._read_regular_text(path)

    def test_citation_binds_stored_utf8_and_crlf_through_configured_root_alias(self):
        path = self.corpus / (EPOCH + ".md")
        path.parent.mkdir(parents=True)
        raw = "## Époch\r\nSEKHMET restarted\r\nwireplumber\r\n".encode("utf-8")
        path.write_bytes(raw)
        alias_path = self.corpus / "configured"
        alias_path.symlink_to(self.corpus, target_is_directory=True)
        excerpt = "SEKHMET restarted wireplumber"
        with self.recall_from(EPOCH, excerpt), \
                mock.patch.object(siatakes, "CORPUS", str(alias_path)):
            _evidence, admitted, snapshots = siatakes._grading_evidence(CLAIM)
        self.assertEqual(admitted, {EPOCH})
        self.assertEqual(snapshots, [{"slug": EPOCH, "excerpt": excerpt,
                                      "page_size": len(raw),
                                      "page_sha256": hashlib.sha256(raw).hexdigest()}])

    def test_current_organ_does_not_mask_stale_recall_for_same_slug(self):
        self.write_page(EVENT, 128)
        with self.recall_from(EVENT, "different indexed text"), \
                mock.patch.object(siatakes, "_judge_run") as judge:
            verdict, detail = siatakes.judge_claim(
                "pacman restart", created="2026-08-01T00:00:00Z",
                deadline="2026-08-31")
        self.assertIsNone(verdict)
        self.assertIn("excerpt is stale", detail)
        judge.assert_not_called()

    def test_new_window_page_during_final_binding_refuses_before_judge(self):
        self.write_page(EVENT, 128)
        read = siatakes._read_grading_evidence_page
        calls = []

        def add_page(slug):
            calls.append(slug)
            if len(calls) == 2:
                self.write_page("events/pacman/2026-08-27", 128)
            return read(slug)

        with self.recall_from(EVENT), \
                mock.patch.object(siatakes, "_read_grading_evidence_page", side_effect=add_page), \
                mock.patch.object(siatakes, "_judge_run") as judge:
            verdict, detail = siatakes.judge_claim(
                "pacman restart", created="2026-08-01T00:00:00Z",
                deadline="2026-08-31")
        self.assertEqual(calls, [EVENT, EVENT])
        self.assertIsNone(verdict)
        self.assertIn("changed while reading", detail)
        judge.assert_not_called()

    def test_in_place_edit_to_earlier_page_during_later_read_refuses(self):
        later = "events/pacman/2026-08-27"
        self.write_page(EVENT, 128)
        self.write_page(later, 128)
        read = siatakes._read_grading_evidence_page
        calls = []

        def edit_earlier(slug):
            calls.append(slug)
            if len(calls) == 4:
                self.write_page(EVENT, 129)
            return read(slug)

        with self.recall_from(EVENT), \
                mock.patch.object(siatakes, "_read_grading_evidence_page", side_effect=edit_earlier), \
                mock.patch.object(siatakes, "_judge_run", return_value=("", "unexpected")) as judge:
            verdict, detail = siatakes.judge_claim(
                "pacman restart", created="2026-08-01T00:00:00Z",
                deadline="2026-08-31")
        self.assertEqual(calls, [EVENT, later, EVENT, later])
        self.assertIsNone(verdict)
        self.assertIn("changed while reading", detail)
        judge.assert_not_called()
