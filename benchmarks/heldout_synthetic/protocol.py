"""Offline scoring contracts for explicitly synthetic SIA fixtures."""
import hashlib
import json
import math
import re
import unicodedata
from collections import Counter

INPUT = "sia-synthetic-input-v1"
GOLD = "sia-synthetic-gold-v1"
ROWS = "sia-synthetic-staged-rows-v1"
SPLITS = ("development", "heldout")
CLASSES = ("direct", "paraphrase", "two-source", "superseded", "conflict", "absent")
NEGATIVE = CLASSES[-2:]
CUTOFFS = (1, 3, 5, 8)
ORIGINS = ("evidence", "derived", "model", "legacy-unlabeled")
TOKEN = re.compile(r"[a-z0-9][a-z0-9/_-]{0,94}")
MAX_JSON = 4 * 1024 * 1024


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def fields(value, *names):
    require(type(value) is dict and value.keys() == set(names), "invalid fields")
    return value


def roster(value, maximum):
    require(type(value) is list and len(value) <= maximum, "invalid roster size")
    return value


def token(value):
    require(isinstance(value, str) and TOKEN.fullmatch(value) is not None,
            "invalid identifier")
    require(all(value.split("/")), "empty identifier component")
    return value


def utf8(value, maximum):
    require(isinstance(value, str), "expected text")
    data = value.encode("utf-8")
    require(0 < len(data) <= maximum and bool(value.strip()) and "\x00" not in value,
            "invalid text size or content")
    return data


def normalized(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize(
        "NFKC", value).casefold()))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def exact_span(data, start, end):
    require(type(start) is int and type(end) is int and 0 <= start < end <= len(data),
            "invalid byte span")
    return data[start:end].decode("utf-8")


def remember(seen, key, split):
    require(seen.setdefault(key, split) == split, "cross-split reuse: " + key[0])


def unique(seen, key):
    require(key not in seen, "duplicate fixture identity or normalized text")
    seen.add(key)


def read_bytes(path, maximum=MAX_JSON):
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    require(len(data) <= maximum, "input byte limit exceeded")
    return data


def decode(data):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON object key")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("nonstandard JSON number")

    return json.loads(data.decode("utf-8"), object_pairs_hook=object_pairs,
                      parse_constant=reject_constant)


def load(path):
    return decode(read_bytes(path))


def page_bytes(page):
    title = json.dumps(page["title"], ensure_ascii=False)
    header = f'---\ntitle: {title}\ntype: note\norigin: {page["origin"]}\n---\n'
    return (header + page["body"]).encode("utf-8")


def read_input(document):
    fields(document, "schema", "profile", "splits")
    require(document["schema"] == INPUT and document["profile"] in ("demo", "protocol"),
            "expected explicitly synthetic input and profile")
    fields(document["splits"], *SPLITS)
    pages, queries = {}, {}
    seen = set()
    for split in SPLITS:
        item = fields(document["splits"][split], "pages", "queries")
        for page in roster(item["pages"], 156):
            fields(page, "slug", "title", "origin", "body")
            slug = token(page["slug"])
            require(slug.startswith("notes/synthetic/") and page["origin"] in ORIGINS,
                    "invalid synthetic page identity or origin")
            utf8(page["title"], 120)
            utf8(page["body"], 8192)
            require(len(page_bytes(page)) <= 8192 and not page["body"].startswith("---"),
                    "page byte ceiling or nested front matter")
            unique(seen, ("slug", slug))
            unique(seen, ("body", normalized(page["body"])))
            pages[slug] = (split, page)
        for query in roster(item["queries"], 48):
            fields(query, "id", "text")
            key = token(query["id"])
            utf8(query["text"], 500)
            unique(seen, ("query-id", key))
            unique(seen, ("query-text", normalized(query["text"])))
            queries[key] = split
    return pages, queries


def contains_phrase(text, phrase):
    return f" {phrase} " in f" {text} "


def read_support(case, family, pages, split, exposures):
    spans = {}
    locations = set()
    for span in roster(case["spans"], 8):
        fields(span, "id", "slug", "field", "start", "end", "text")
        key = token(span["id"])
        slug = token(span["slug"])
        region = span["field"]
        require(slug in family and region in ("title", "body"), "span outside its family")
        page = pages[slug][1]
        data = page[region].encode("utf-8")
        text = exact_span(data, span["start"], span["end"])
        require(utf8(span["text"], 1024).decode() == text and normalized(text),
                "gold span bytes mismatch")
        unique(locations, (slug, region, span["start"], span["end"]))
        require(key not in spans, "duplicate span ID")
        spans[key] = span
        exposures.add((split, normalized(text)))
    support = []
    for alternative in roster(case["support_sets"], 8):
        keys = [token(key) for key in roster(alternative, 8)]
        group = frozenset(keys)
        require(group and len(group) == len(keys) and group <= spans.keys()
                and group not in support, "invalid support set")
        if case["class"] == "two-source":
            require(len({spans[key]["slug"] for key in group}) >= 2,
                    "two-source support needs distinct pages")
        support.append(group)
    negative = case["class"] in NEGATIVE
    require(bool(support) != negative
            and set().union(*support) == spans.keys(), "support and case class mismatch")
    return spans, support


def read_cases(gold, pages, queries):
    fields(gold, "schema", "cases")
    require(gold["schema"] == GOLD, "expected synthetic gold")
    cases, labels, exposures, values, assigned = {}, {}, set(), set(), set()
    for case in roster(gold["cases"], 72):
        fields(case, "id", "class", "family", "entities", "event", "template",
               "pages", "spans", "support_sets", "answer_values")
        key = token(case["id"])
        require(key in queries and key not in cases and case["class"] in CLASSES,
                "invalid case identity or class")
        split = queries[key]
        unique(assigned, ("family", token(case["family"])))
        entities = roster(case["entities"], 8)
        require(entities, "missing entity identity")
        for entity in entities:
            remember(labels, ("entity", token(entity)), split)
        for field in ("event", "template"):
            remember(labels, (field, token(case[field])), split)
        family = roster(case["pages"], 3)
        require(len(family) == 3, "expected three pages per family")
        for slug in family:
            token(slug)
            require(slug in pages and pages[slug][0] == split, "family page split mismatch")
            unique(assigned, ("page", slug))
        spans, support = read_support(case, family, pages, split, exposures)
        answer_values = roster(case["answer_values"], 8)
        require(bool(answer_values) == bool(support), "missing or unexpected answer values")
        for value in answer_values:
            utf8(value, 120)
            phrase = normalized(value)
            require(phrase and any(contains_phrase(normalized(span["text"]), phrase)
                                   for span in spans.values()), "answer value absent from spans")
            values.add((split, phrase))
        cases[key] = (case["class"], spans, support)
    require(cases.keys() == queries.keys(), "gold coverage must match query roster")
    return cases, exposures, values


def validate(document, gold):
    pages, queries = read_input(document)
    cases, exposures, values = read_cases(gold, pages, queries)
    for slug, (split, page) in pages.items():
        metadata = (normalized(slug), normalized(page["title"]))
        body = normalized(page["body"])
        require(not any(other == split and any(contains_phrase(field, phrase)
                                               for field in metadata)
                        for other, phrase in values), "answer value in indexed metadata")
        require(not any(other != split and any(contains_phrase(field, phrase)
                                               for field in (*metadata, body))
                        for other, phrase in exposures), "evidence span reused across splits")
    for split, per_class in zip(SPLITS, (4, 8)):
        counts = Counter(cases[key][0] for key in queries if queries[key] == split)
        if document["profile"] == "protocol":
            require(counts == Counter(dict.fromkeys(CLASSES, per_class))
                    and sum(owner == split for owner, _ in pages.values())
                    == per_class * 18 + 12, "fixed protocol split mismatch")
        else:
            require(any(counts[k] for k in NEGATIVE)
                    and any(counts[k] for k in CLASSES[:-2]),
                    "demo split needs both answerable and abstention cases")
    return pages, queries, cases
