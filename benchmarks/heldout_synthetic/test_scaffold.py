"""Standard-library self-tests with invented rows, never a retrieval run."""
import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import score

from protocol import ROWS, digest, load, page_bytes, validate
from score import calibrate, decision, score_split, summarize

FIXTURE = Path(__file__).resolve().parent / "fixture"


class FixtureCase(unittest.TestCase):
    def setUp(self):
        self.fixture = load(FIXTURE / "input.json")
        self.gold = load(FIXTURE / "gold.json")
        self.pages, self.queries, self.cases = validate(self.fixture, self.gold)

    def scores(self, split, *results):
        return score_split({"schema": ROWS, "split": split, "results": list(results)},
                           split, self.pages, self.queries, self.cases)

    def row(self, slug, score):
        page = self.pages["notes/synthetic/" + slug][1]
        return {"slug": page["slug"], "source": "sia", "origin": page["origin"],
                "page_sha256": digest(page_bytes(page)), "score": score,
                "excerpts": [{"field": "body", "start": 0,
                              "end": len(page["body"].encode()), "text": page["body"]}]}


class Scaffold(FixtureCase):
    def test_independent_halves_do_not_combine_alternative_sets(self):
        staged = {"id": "d1", "status": "ok",
                  "rows": [self.row("reef-1", 0.8), self.row("reef-3", 0.7)]}
        ranking = self.scores("development", staged)["d1"]["ranking"]
        self.assertEqual(ranking["recall"], dict.fromkeys(("1", "3", "5", "8"), 0.5))
        self.assertEqual(ranking["reciprocal_rank"], 1)
        self.assertFalse(ranking["complete"])

    def test_alternative_support_needs_all_items_and_rank_uses_first_hit(self):
        staged = {"id": "d1", "status": "ok",
                  "rows": [self.row("plaza-1", 0.9), self.row("reef-3", 0.8),
                           self.row("reef-2", 0.7)]}
        case = self.scores("development", staged)["d1"]
        self.assertEqual(case["ranking"]["recall"]["1"], 0)
        self.assertEqual(case["ranking"]["reciprocal_rank"], 0.5)
        self.assertTrue(case["ranking"]["complete"])

    def test_clipped_excerpt_is_valid_but_does_not_ground_the_span(self):
        row = self.row("reef-1", 0.8)
        excerpt = row["excerpts"][0]
        clipped = excerpt["text"].split("Amber")[0]
        excerpt.update(text=clipped, end=len(clipped.encode()))
        staged = {"id": "d1", "status": "ok", "rows": [row, self.row("reef-2", 0.7)]}
        case = self.scores("development", staged)["d1"]
        self.assertEqual(case["evidence_errors"], {})
        self.assertEqual(case["ranking"]["recall"]["8"], 0.5)
        self.assertFalse(case["ranking"]["complete"])

    def test_misattribution_and_mismatched_excerpt_get_no_credit(self):
        for field, value, error in (
            ("source", "other", "source-or-page"),
            ("origin", "model", "origin-or-digest"),
            ("page_sha256", "0" * 64, "origin-or-digest"),
            ("slug", "notes/synthetic/orchard-1", "source-or-page"),
            ("excerpts", [{"field": "body", "start": 0, "end": 5, "text": "Wrong"}],
             "excerpt-mismatch"),
        ):
            with self.subTest(field=field):
                row = self.row("reef-1", 0.8)
                row[field] = value
                case = self.scores("development", {"id": "d1", "status": "ok",
                                                    "rows": [row]})["d1"]
                self.assertEqual(case["evidence_errors"], {error: 1})
                self.assertEqual(case["ranking"]["recall"]["8"], 0)

    def test_failures_stay_in_fixed_denominators(self):
        for status in ("error", "refused", "timeout", "degraded", "malformed", "missing",
                       "duplicate"):
            with self.subTest(status=status):
                record = {"id": "d1", "status": status, "rows": []}
                staged = [] if status == "missing" else [record]
                if status == "duplicate":
                    staged *= 2
                negatives = {"id": "d2", "status": "timeout", "rows": []}
                cases = self.scores("development", *staged, negatives)
                report = summarize(cases, None)
                self.assertEqual(cases["d1"]["status"], status)
                self.assertEqual(report["outcome_counts"]["failure"], 2)
                self.assertEqual(report["case_count"], 2)
                self.assertEqual(report["answerable_count"], 1)
                self.assertEqual(report["macro_recall"]["8"], 0)
                self.assertEqual(report["false_return_rate"]["absent"], 0)
                self.assertIsNone(report["grounded_precision"])

    def test_threshold_is_fit_on_development_and_ties_abstain_more(self):
        dev = self.scores("development",
                          {"id": "d1", "status": "ok",
                           "rows": [self.row("reef-3", 0.7), self.row("reef-2", 0.6)]},
                          {"id": "d2", "status": "ok", "rows": [self.row("plaza-1", 0.5)]})
        threshold = calibrate(dev)
        self.assertEqual(threshold, 0.7)
        held = self.scores("heldout",
                           {"id": "h1", "status": "ok", "rows": [self.row("orchard-1", 0.6)]},
                           {"id": "h2", "status": "no-match", "rows": []})
        self.assertEqual(decision(held["h1"], threshold), "abstain")
        with self.assertRaisesRegex(ValueError, "development rows only"):
            calibrate(held)
        report = summarize(held, threshold)
        self.assertEqual(report["outcome_counts"]["native_no_match"], 1)
        self.assertEqual(report["false_abstention_rate"], 1)
        self.assertIsNone(calibrate(self.scores("development")))

    def test_leakage_refusals(self):
        for field in ("entities", "event", "template"):
            with self.subTest(field=field):
                gold = copy.deepcopy(self.gold)
                gold["cases"][2][field] = gold["cases"][0][field]
                with self.assertRaisesRegex(ValueError, "cross-split reuse"):
                    validate(self.fixture, gold)
        pages = self.fixture["splits"]["heldout"]["pages"]
        pages[-1]["body"] += " Copper Finch."
        with self.assertRaisesRegex(ValueError, "evidence span reused"):
            validate(self.fixture, self.gold)
        pages[-1]["body"] = "A separate fictional page."
        pages[-1]["title"] = "Birch Shelter update"
        with self.assertRaisesRegex(ValueError, "answer value in indexed metadata"):
            validate(self.fixture, self.gold)

    def test_fixture_cannot_claim_full_split_and_gold_cannot_enter_input(self):
        self.fixture["profile"] = "protocol"
        with self.assertRaisesRegex(ValueError, "fixed protocol split"):
            validate(self.fixture, self.gold)
        self.fixture["splits"]["development"]["pages"][0]["support_sets"] = []
        with self.assertRaisesRegex(ValueError, "invalid fields"):
            validate(self.fixture, self.gold)


class ThresholdPhaseTests(FixtureCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        self.input_path = directory / "input.json"
        self.gold_path = directory / "gold.json"
        self.dev_path = directory / "development.json"
        self.held_path = directory / "heldout.json"
        self.manifest = directory / "threshold.json"
        self.write_json(self.input_path, self.fixture)
        self.write_json(self.gold_path, self.gold)
        dev = [{"id": "d1", "status": "ok",
                "rows": [self.row("reef-3", 0.7), self.row("reef-2", 0.6)]},
               {"id": "d2", "status": "no-match", "rows": []}]
        held = [{"id": "h1", "status": "ok", "rows": [self.row("orchard-1", 0.6)]},
                {"id": "h2", "status": "timeout", "rows": []}]
        self.write_json(self.dev_path, {"schema": ROWS, "split": "development", "results": dev})
        self.write_json(self.held_path, {"schema": ROWS, "split": "heldout", "results": held})

    @staticmethod
    def write_json(path, document):
        path.write_text(json.dumps(document), encoding="utf-8")

    def invoke(self, phase, receipt=None, expected_error=None):
        argv = [phase, str(self.input_path), str(self.gold_path), str(self.dev_path),
                "--manifest", str(self.manifest)]
        if phase == "heldout":
            argv += ["--expected-manifest-sha256", receipt, str(self.held_path)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            if expected_error:
                with self.assertRaises(SystemExit) as exit_status:
                    score.main(argv)
                self.assertEqual(exit_status.exception.code, 2)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn(expected_error, stderr.getvalue())
                return None
            score.main(argv)
        self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue())

    def test_separate_phases_use_frozen_threshold_without_refitting(self):
        original = self.held_path.read_bytes()
        self.held_path.unlink()
        frozen = self.invoke("calibrate")
        self.assertEqual(frozen["threshold"], 0.7)
        self.assertNotIn("heldout", frozen)
        self.held_path.write_bytes(original)
        with mock.patch.object(score, "calibrate", side_effect=AssertionError("refit called")):
            held = self.invoke("heldout", frozen["manifest_sha256"])
        self.assertEqual(held["threshold"], 0.7)
        self.assertEqual(held["cases"]["h1"]["decision"], "abstain")
        self.assertEqual(held["cases"]["h2"]["decision"], "failure")
        self.assertEqual(held["heldout"]["case_count"], 2)
        self.assertNotIn("development", held)

    def test_manifest_digest_detects_threshold_tampering(self):
        frozen = self.invoke("calibrate")
        manifest = load(self.manifest)
        manifest["threshold"] = 0.1
        self.write_json(self.manifest, manifest)
        self.invoke("heldout", frozen["manifest_sha256"], "manifest digest mismatch")

    def test_invalid_and_oversized_manifest_are_refused_even_with_matching_digest(self):
        self.invoke("calibrate")
        manifest = load(self.manifest)
        manifest["threshold"] = True
        self.write_json(self.manifest, manifest)
        self.invoke("heldout", digest(self.manifest.read_bytes()), "invalid frozen threshold")
        oversized = b" " * (score.MAX_MANIFEST_BYTES + 1)
        self.manifest.write_bytes(oversized)
        self.invoke("heldout", digest(oversized), "input byte limit exceeded")

    def test_changed_input_bytes_and_scorer_are_refused(self):
        frozen = self.invoke("calibrate")
        receipt = frozen["manifest_sha256"]
        for path, field in ((self.input_path, "fixture_sha256"), (self.gold_path, "gold_sha256"),
                            (self.dev_path, "development_rows_sha256")):
            with self.subTest(field=field):
                old = path.read_bytes()
                path.write_bytes(old + b" ")
                self.invoke("heldout", receipt, "binding mismatch: " + field)
                path.write_bytes(old)
        read_bytes = score.read_bytes

        def changed_scorer(path, *args):
            data = read_bytes(path, *args)
            return data + b"# changed scorer\n" if path.name == "protocol.py" else data

        with mock.patch.object(score, "read_bytes", side_effect=changed_scorer):
            self.invoke("heldout", receipt, "binding mismatch: scorer_sha256")

    def test_globally_malformed_development_receipt_writes_no_report_or_manifest(self):
        staged = load(self.dev_path)
        staged["results"].append({"status": "timeout", "rows": []})
        self.write_json(self.dev_path, staged)
        self.invoke("calibrate", expected_error="invalid identifier")
        self.assertFalse(self.manifest.exists())

    def test_globally_malformed_heldout_receipt_writes_no_partial_report(self):
        frozen = self.invoke("calibrate")
        original = load(self.held_path)
        for invalid, message in (
            (dict(original, results=original["results"] + [None]), "unidentifiable staged result"),
            (dict(original, results=original["results"] + [{"id": "unknown"}]), "outside split"),
            (dict(original, results={"h1": original["results"][0]}), "invalid roster size"),
        ):
            with self.subTest(message=message):
                self.write_json(self.held_path, invalid)
                self.invoke("heldout", frozen["manifest_sha256"], message)
        self.assertEqual(digest(self.manifest.read_bytes()), frozen["manifest_sha256"])


if __name__ == "__main__":
    unittest.main()
