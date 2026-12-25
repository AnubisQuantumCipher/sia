# Offline synthetic retrieval scorer scaffold

Base SIA commit `514779ddf9ba6dcd4b5d1dafabac602910751cb3`.

This directory validates explicitly synthetic data and scores **staged surrogate
rows**. The included four-question demo is a schema and scorer fixture. It
contains no observations from SIA, gbrain, an index, or a model. The scorer
does not launch any of them. No retrieval result or product gate follows from
these self-tests.

## Run locally

From this directory, with Python 3.10 or newer:

```sh
(ulimit -v 250000; nice -n 15 timeout 20s python -B -m unittest -v test_scaffold)
(ulimit -v 250000; nice -n 15 timeout 20s python -B score.py validate fixture/input.json fixture/gold.json)
```

The second command validates the demo and reports its population. For a
scorer exercise with your own staged rows, run the two phases separately:

```sh
python -B score.py calibrate fixture/input.json fixture/gold.json DEVELOPMENT.json \
  --manifest threshold.json
python -B score.py heldout fixture/input.json fixture/gold.json DEVELOPMENT.json HELDOUT.json \
  --manifest threshold.json --expected-manifest-sha256 REVIEWER_PINNED_DIGEST
```

Calibration does not take held-out rows and creates a new manifest path
exclusively. Its report gives the manifest SHA-256 to pin and record before
the held-out phase. The manifest is bounded to 2,048 bytes and binds the
threshold to the exact bytes of `score.py`, `protocol.py`, the fixture, gold,
and development rows. Held-out scoring requires the expected digest supplied
separately, verifies all bindings before reading held-out rows, and uses
the frozen threshold without refitting. It hashes development rows without
parsing or rescoring them. Use a stable, reviewed copy of the scorer files
through both phases.

A local hash manifest by itself cannot prove when it was frozen or prevent a
later calibration or held-out rerun. Independent custody of the expected
digest and a record of first held-out execution are required to support
chronology. Computing a new expected digest from the manifest at held-out
time defeats that check. The digest is not runtime attestation. All staged
rows remain surrogates even when the input profile is `protocol`. An arm
comparison and live transport capture are outside this scaffold.

## Three inputs

- **Corpus and questions.** `fixture/input.json` uses
  `sia-synthetic-input-v1`. Each split provides pages with slug, title, origin
  and Markdown body, plus questions with opaque ID and text. A future driver
  may receive the selected split only. Materialize only the pages, using
  `page_bytes` for canonical UTF-8 Markdown, under the stated slugs. Questions
  go to the query runner as arguments. Neither the input JSON nor query or
  scorer records belong in the corpus Git repository.
- **Gold.** `fixture/gold.json` uses `sia-synthetic-gold-v1`. Each question
  appears exactly once, with class, family, entity/event/template labels,
  three owned page slugs, exact spans, alternative support sets and literal
  answer values for metadata checks. A span identifies its page, title or
  body, half-open UTF-8 byte range and exact text. Each support set lists the
  spans that must all be present. Conflict and absent cases have no support
  sets. Only the offline validator and scorer read gold. In a held-out run,
  a reviewer validates and seals gold separately, then releases it for scoring
  after sealing query outputs. The fixture files here are both visible for
  review and have never constituted a held-out run.
- **Staged rows.** Each file uses
  `{"schema":"sia-synthetic-staged-rows-v1","split":"development","results":[]}`
  with the corresponding split name. A result has `id`, `status`, and
  `rows`. Status is `ok`, `no-match`, `timeout`, `refused`, `degraded`, or
  `error`. Only `ok` carries rows. Give each row `source`, `slug`, `origin`,
  `page_sha256` over the complete canonical Markdown, finite `score`, and
  `excerpts` with `field`, `start`, `end`, and `text`. Use admitted
  page-level order, at most eight distinct slugs, and at most two excerpts
  per row. Repeated receipts and malformed receipts with a known query ID
  fail that query and stay in the denominator. A globally malformed
  document, unknown query ID, or unidentifiable receipt refuses the entire
  phase with exit status 2 and no partial report. If this occurs during
  calibration, it creates no threshold manifest.

## Split and scoring

The `protocol` profile requires four development and eight held-out cases in
each of the six classes (direct, paraphrase, two-source, superseded, conflict,
absent). Each case owns three pages and each split has 12 additional pages.
This gives 24/48 questions and 84/156 pages. The validator checks exact
rosters, span bytes, family page ownership, repeated entity/event/template
labels across splits, duplicate normalized page bodies and questions, gold
span reuse across splits, and declared literal answer values in titles or
slugs. Gold labeling is strictly separate from public input. Independent
review must still identify unlabeled aliases, paraphrased duplicates,
template variants, and metadata shortcuts. A spelling check cannot establish
semantic independence or whether a gold label is complete.

Score at 1, 3, 5 and 8. Each query's recall is the largest fraction of any
single support set recovered in the prefix. Reciprocal rank uses the first
row with any valid span. Complete support requires all items of at least
one set. Exact excerpt bytes, source `sia`, the page digest, and origin must
agree for an item to count. A clipped span gets zero credit even when the
remaining excerpt is an exact match. Record evidence errors per row or
excerpt. Keep missing, duplicate, malformed and unsuccessful query receipts
in the fixed population and score answerable failures at zero.

The benchmark-only decision rule accepts a nonempty result at or above the
threshold. Choose a threshold from development top scores and the option to
always abstain. Maximize balanced accuracy over grounded returns for
answerable cases and abstentions for negative cases, preferring the higher
threshold on a tie. `null` means always abstain. Freeze this threshold
in the development manifest. Explicit no-match abstains.
Infrastructure failures count as failures and cannot become correct
abstentions. Report all statuses, coverage, grounded precision among
returns, grounded-return rate, false abstention rate and separate false
return rates for conflict and absent cases. Denominators include all
eligible queries. A ratio with no eligible cases is JSON `null`.

Conflict cases contribute to abstention and false-return metrics.
Retrieval of the competing evidence in a conflict case is not separately
scored. This scaffold does not separately annotate stale spans, evaluate hybrid
chunk rosters beyond the excerpt and page limits, or implement a normalizer
for shipped clipping. An exact substring can be staged for a self-test.
Future trace adapters must establish the mapping between actual native and
displayed text and source bytes, including whitespace transformations,
duplicate locations and clipping boundaries. Ambiguous mappings receive
no evidence credit.

## Real execution and acceptance evidence

Use the shipped `bin/sia` path `ask --no-touch`, including
`_gbrain_query`, `bin/sialib.py:gbrain`,
`bin/siasourceengine.py:compatibility_gbrain`, and
`bin/siamind.py:ppr_rerank` with associative reranking disabled. Build each
fixture in its own fresh PGLite database by committing Markdown, registering
source `sia`, and syncing. Capture the same invocation's actual native
rows and the rendered excerpts separately. Compare native hybrid ordering,
real gbrain keyword search, and the shipped path against a separately
built no-embedding index. `tests/test_gbrain_contract.py` shows the real
local fixture seam. `tests/test_cli.py` patches query output for parser
controls. Known-slug recall, staged rows, canned vectors, and answer-key
lookups receive no retrieval credit.

Before launch, independently pin the Git corpus, SIA source, shipped schema
pack, gbrain source and lockfile, overlay bytes and resulting tree in
`GBRAIN_PIN`, build receipt, and exact executable digest. Pin the local
Ollama package and `nomic-embed-text:v1.5` manifest and blobs if using hybrid.
Use fresh private paths, an isolated environment with no resident mounts,
credentials, provider routing or network egress, and private loopback
only for the pinned CPU model. Record the command, executable and database
identity, sync status, source roster, exit status, diagnostics and retrieval
mode for every query. Hybrid acceptance requires persisted document
embeddings, a successful query embedding and completed real vector search
per query, plus a positive vector-path smoke control. Missing vector
telemetry, keyword fallback, a missing or mismatched artifact, or a failed
isolation check leaves hybrid unexercised or failed as appropriate.
The separately declared keyword and no-embedding arms retain their own
coverage. A self-reported version and absence of warnings do not establish
provenance or vector execution.

A future run needs independent evidence for the offline engine/model
closure, actual vector-branch observability, strict artifact and output
chain, safe corpus materialization, and exact native/display mapping.
Proposed runtime ceilings are one CPU worker, 8 KiB/page, 500 bytes/query,
30 seconds/query, 10 minutes/index, 150 minutes/pass, 4 GiB RAM and 6 GiB
scratch, with 16 MiB across stdout and stderr per command. Enforce limits
across subprocess trees and retain failure receipts. The scaffold itself
has a separate 256 MiB RAM and 100 MiB workspace envelope and a 4 MiB
limit on each input JSON file.

Accept a later run for review with frozen fixture and artifact manifests,
one receipt per planned arm/query, raw and rendered output digests, scored
case results, and independent replay from empty storage. Replay must match
ranked identities, evidence and decisions. Report timing separately and
report paired results by class. A successful scaffold self-test leaves
synthetic retrieval quality, real-world quality, and production-scale
behavior unverified. The next step is independent review of the schema and
scorer before authoring and sealing the full fixture.
