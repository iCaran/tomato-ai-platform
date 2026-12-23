"""Compare two semantic gates on eligible, synthetic single-turn requests."""

import asyncio
import json
import math
import os
import re
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

from scripts.cache_pairs import NEAR_MISSES, PARAPHRASES
from tomato.cache import embed, facts
from tomato.config import EMBED_DIM, EMBED_MODEL, EMBED_PREFIX

DATES = set("""january february march april may june july august september october november december
    jan feb mar apr jun jul aug sep sept oct nov dec monday tuesday wednesday thursday friday
    saturday sunday mon tue wed thu fri sat sun""".split())
NEGATIONS = {"no", "not", "never", "neither", "nor", "without", "cannot", "none"}
OPENERS = set("""how what what's when where why who is are was were please explain do does did
    can could would should will has have may tell show send use visit check cancel return ship""".split())
ID = re.compile(r"(?:\b(?:id|order|ticket|code|coupon|reference|account|sku|invoice|identifier|ref|"
                r"booking|number)\b[\s:#=]+|#)(?!(?:before|after|for|from|to|on|in|with|by|is)\b)"
                r"([\w.-]+)", re.I)
TOKEN = re.compile(r"[+-]?\w+(?:['./-]\w+)*")


def fact_sets(text):
    # Treat digit-bearing tokens (including ISO dates and alphanumeric IDs) as indivisible.
    # Case also matters for labelled IDs. Ignore routine sentence-initial capitals.
    text = text.replace("’", "'")
    ids = {value.rstrip(".") for value in ID.findall(text)}
    numbers, dates, negatives, names = set(), set(), set(), set()
    for i, word in enumerate(TOKEN.findall(text)):
        lower = word.lower()
        if any(c.isdigit() for c in word):
            numbers.add(word)
        elif lower in DATES:
            dates.add(lower)
        elif lower in NEGATIONS or lower.endswith("n't"):
            negatives.add(lower)
        elif word != "I" and any(c.isupper() for c in word) and (i or lower not in OPENERS):
            names.add(word)
    return numbers, ids, dates, negatives, names


def cases():
    for left, right in PARAPHRASES:
        yield "Paraphrase", left, right
    for category, pairs in NEAR_MISSES.items():
        for left, right in pairs:
            yield category, left, right


def decisions(left, right, score):
    return (score > 0.98 and facts(left) == facts(right),
            score > 0.95 and fact_sets(left) == fact_sets(right))


def cosine(a, b):
    return math.sumprod(a, b) / (math.hypot(*a) * math.hypot(*b))


def report(scores):
    counts = [[0, 0], [0, 0]]
    print("| # | Class | First text | Second text | Cosine | A | B |")
    print("| ---: | --- | --- | --- | ---: | --- | --- |")
    for i, (category, left, right) in enumerate(cases(), 1):
        score = scores[left, right]
        hits = decisions(left, right, score)
        for count, hit in zip(counts, hits):
            count[category != "Paraphrase"] += hit
        x, y = ("hit" if hit else "miss" for hit in hits)
        print(f"| {i} | {category} | {left} | {right} | {score:.6f} | {x} | {y} |")
    print()
    for design, (correct, wrong) in zip("AB", counts):
        print(f"- {design} had {correct} correct hits and {wrong} wrong hits.")
    safe = [(correct, design) for design, (correct, wrong) in zip("AB", counts) if not wrong]
    if safe:
        print(f"- Choose {max(safe, key=lambda item: item[0])[1]} on this small sample.")
    else:
        print("- Neither design passed the zero-wrong-hit requirement.")


async def measure(path):
    # Keep successful calls across interruptions, keyed by the actual embedding inputs.
    config = [EMBED_MODEL, EMBED_DIM, EMBED_PREFIX]
    saved = json.loads(path.read_text()) if path.exists() else {}
    vectors = saved["vectors"] if saved.get("config") == config else {}
    # Score the cases where intent depends on cosine first.
    pairs = [(a, b) for _, a, b in cases()]
    texts = dict.fromkeys(text for pair in NEAR_MISSES["Intent"] + pairs for text in pair)
    async with httpx.AsyncClient() as http:
        for text in texts:
            if text in vectors:
                continue
            try:
                vectors[text] = await embed(http, os.environ["GEMINI_API_KEY"], text)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 429:
                    raise
                await asyncio.sleep(60)
                vectors[text] = await embed(http, os.environ["GEMINI_API_KEY"], text)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps({"config": config, "vectors": vectors}))
            temp.replace(path)
            print(f"{len(vectors)}/{len(texts)} vectors", file=sys.stderr)
    return {(a, b): cosine(vectors[a], vectors[b]) for a, b in pairs}


if __name__ == "__main__":
    load_dotenv()
    try:
        report(asyncio.run(measure(Path(".cache-scores.json"))))
    except httpx.HTTPError as exc:
        reason = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
        sys.exit(f"Gemini embedding failed ({reason}). Rerun to resume.")
