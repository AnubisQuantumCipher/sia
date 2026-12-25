"""Score staged surrogates only. This module has no retrieval runner."""
import argparse
import json
import math
from collections import Counter
from pathlib import Path

from protocol import (CUTOFFS, ROWS, SPLITS, digest, exact_span, fields, load,
                      page_bytes, require, roster, token, utf8, validate)

FAILURES = ("error", "refused", "timeout", "degraded")
SURROGATE = "STAGED SURROGATE. NO RETRIEVAL EVIDENCE."


def stage(document, split, queries):
    fields(document, "schema", "split", "results")
    require(document["schema"] == ROWS and document["split"] == split,
            "expected staged rows for exact split")
    results = {}
    for result in roster(document["results"], 96):
        require(type(result) is dict, "unidentifiable staged result")
        key = token(result.get("id"))
        require(queries.get(key) == split, "staged result outside split roster")
        results[key] = None if key in results else result
    return results


def validate_row(row):
    fields(row, "source", "slug", "origin", "page_sha256", "score", "excerpts")
    token(row["slug"])
    for label in ("source", "origin", "page_sha256"):
        utf8(row[label], 64)
    score = row["score"]
    require(type(score) in (int, float) and -1e12 <= score <= 1e12
            and math.isfinite(score), "invalid score")
    for excerpt in roster(row["excerpts"], 2):
        fields(excerpt, "field", "start", "end", "text")
        require(excerpt["field"] in ("title", "body")
                and type(excerpt["start"]) is int and type(excerpt["end"]) is int,
                "invalid staged excerpt")
        utf8(excerpt["text"], 8192)


def matched(row, spans, split, pages, errors):
    slug = row["slug"]
    page_entry = pages.get(slug)
    if row["source"] != "sia" or page_entry is None or page_entry[0] != split:
        errors["source-or-page"] += 1
        return set()
    page = page_entry[1]
    if row["origin"] != page["origin"] or row["page_sha256"] != digest(page_bytes(page)):
        errors["origin-or-digest"] += 1
        return set()
    hits = set()
    for excerpt in row["excerpts"]:
        region = excerpt["field"]
        start, end = excerpt["start"], excerpt["end"]
        try:
            actual = exact_span(page[region].encode("utf-8"), start, end)
            require(actual == excerpt["text"], "excerpt bytes mismatch")
        except ValueError:
            errors["excerpt-mismatch"] += 1
            continue
        hits.update(key for key, span in spans.items()
                    if span["slug"] == slug and span["field"] == region
                    and start <= span["start"] and span["end"] <= end)
    return hits


def admit(result):
    fields(result, "id", "status", "rows")
    status = result["status"]
    require(status in ("ok", "no-match", *FAILURES), "invalid status")
    rows = roster(result["rows"], 8)
    require(bool(rows) == (status == "ok"), "status and row count disagree")
    seen = set()
    prior = math.inf
    for row in rows:
        validate_row(row)
        require(row["slug"] not in seen and prior >= row["score"],
                "duplicate slug or scores out of rank order")
        seen.add(row["slug"])
        prior = row["score"]
    return status, rows


def ranking(row_hits, support):
    if not support:
        return None
    recall, reciprocal = {}, 0.0
    for cutoff in CUTOFFS:
        found = set().union(*row_hits[:cutoff])
        recall[str(cutoff)] = max(len(found & group) / len(group) for group in support)
    for rank, hits in enumerate(row_hits, 1):
        if hits:
            reciprocal = 1 / rank
            break
    return {"recall": recall, "reciprocal_rank": reciprocal, "complete": recall["8"] == 1}


def score_split(document, split, pages, queries, cases):
    results = stage(document, split, queries)
    scored = {}
    for key, owner in queries.items():
        if owner != split:
            continue
        category, spans, support = cases[key]
        errors = Counter()
        rows = []
        status = "missing" if key not in results else "duplicate"
        if key in results and results[key] is not None:
            try:
                status, rows = admit(results[key])
            except ValueError:
                status = "malformed"
        hits = [matched(row, spans, split, pages, errors) for row in rows]
        scored[key] = {"split": split, "class": category, "status": status, "answerable": bool(support),
                       "top_score": rows[0]["score"] if rows else None,
                       "evidence_errors": dict(errors), "ranking": ranking(hits, support)}
    return scored


def decision(case, threshold):
    status = case["status"]
    if status == "no-match":
        return "abstain"
    if status != "ok":
        return "failure"
    if threshold is None or case["top_score"] < threshold:
        return "abstain"
    return "return"


def calibrate(development):
    """Return the development-only threshold. None means always abstain."""
    require(all(case["split"] == "development" for case in development.values()),
            "threshold calibration requires development rows only")
    positive = sum(case["answerable"] for case in development.values())
    negative = len(development) - positive
    require(positive and negative, "threshold calibration needs both populations")
    candidates = sorted({case["top_score"] for case in development.values()
                         if case["status"] == "ok"}, reverse=True)
    best_threshold, best = None, -1
    for threshold in [None, *candidates]:
        good_answers, good_abstentions = 0, 0
        for case in development.values():
            outcome = decision(case, threshold)
            if case["answerable"]:
                good_answers += outcome == "return" and case["ranking"]["complete"]
            else:
                good_abstentions += outcome == "abstain"
        objective = good_answers * negative + good_abstentions * positive
        if objective > best:
            best_threshold, best = threshold, objective
    return best_threshold


def summarize(scored, threshold):
    counts = Counter()
    errors = Counter()
    answerable = []
    for case in scored.values():
        outcome = decision(case, threshold)
        case["decision"] = outcome
        counts[outcome] += 1
        counts["native_no_match"] += case["status"] == "no-match"
        errors.update(case["evidence_errors"])
        if case["answerable"]:
            answerable.append(case["ranking"])
            counts["grounded"] += outcome == "return" and case["ranking"]["complete"]
            counts["false_abstention"] += outcome == "abstain"
        else:
            counts["false_return_" + case["class"]] += outcome == "return"
            counts["population_" + case["class"]] += 1
    n = len(answerable)
    require(n > 0, "no answerable cases to summarize")
    returns = counts["return"]
    return {
        "case_count": len(scored), "answerable_count": n,
        "status_counts": dict(Counter(case["status"] for case in scored.values())),
        "outcome_counts": dict(counts), "evidence_error_counts": dict(errors),
        "macro_recall": {str(k): sum(row["recall"][str(k)] for row in answerable) / n
                         for k in CUTOFFS},
        "mrr_at_8": sum(row["reciprocal_rank"] for row in answerable) / n,
        "complete_support_at_8": sum(row["complete"] for row in answerable) / n,
        "coverage": returns / len(scored),
        "grounded_precision": counts["grounded"] / returns if returns else None,
        "grounded_return_rate": counts["grounded"] / n,
        "false_abstention_rate": counts["false_abstention"] / n,
        "false_return_rate": {
            category: counts["false_return_" + category] / counts["population_" + category]
            if counts["population_" + category] else None
            for category in ("conflict", "absent")},
    }


def main():
    parser = argparse.ArgumentParser(description=SURROGATE)
    parser.add_argument("input", type=Path)
    parser.add_argument("gold", type=Path)
    parser.add_argument("--staged-rows", nargs=2, type=Path, metavar=("DEV", "HELDOUT"))
    args = parser.parse_args()
    try:
        fixture = load(args.input)
        pages, queries, cases = validate(fixture, load(args.gold))
        report = {"boundary": SURROGATE, "profile": fixture["profile"],
                  "population": dict(Counter(queries.values()))}
        if args.staged_rows:
            dev = score_split(load(args.staged_rows[0]), SPLITS[0], pages, queries, cases)
            threshold = calibrate(dev)
            held = score_split(load(args.staged_rows[1]), SPLITS[1], pages, queries, cases)
            report.update(development_threshold=threshold,
                          development=summarize(dev, threshold),
                          heldout=summarize(held, threshold), cases={"development": dev,
                                                                    "heldout": held})
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, RecursionError) as exc:
        parser.exit(2, f"{SURROGATE} Refused: {exc}\n")


if __name__ == "__main__":
    main()
