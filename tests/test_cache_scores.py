"""Offline checks for the live Gemini benchmark."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import cache_scores as scores
from tomato import control


def test_team_defaults():
    assert control.Settings().cache_threshold == 0.98
    assert control.Team(name="eval", **control.EvalOptions().model_dump()).cache_threshold == 0.98


def test_published_table():
    report = Path(__file__).parents[1] / "docs" / "CACHE_SCORES.md"
    rows = [line.strip("| ").split(" | ") for line in report.read_text(encoding="utf8").splitlines()
            if line.startswith("| ") and line[2].isdigit()]
    for i, (row, case) in enumerate(zip(rows, scores.cases(), strict=True), 1):
        category, a, b = case
        assert row[:4] == [str(i), category, a, b]
        if row[4] == "—":
            expected = ["?" if passed else "gate" for passed in scores.decisions(a, b, 1)]
        else:
            score = float(row[4].split()[0])
            expected = ["hit" if hit else "miss" for hit in scores.decisions(a, b, score)]
        assert row[5:] == expected


def test_interrupted_run(tmp_path, monkeypatch):
    pair = scores.NEAR_MISSES["Intent"][0]
    monkeypatch.setattr(scores, "cases", lambda: [("Intent", *pair)])
    monkeypatch.setattr(scores, "NEAR_MISSES", {"Intent": [pair]})
    monkeypatch.setenv("GEMINI_API_KEY", "fixture")
    path = tmp_path / "vectors.json"
    denied = httpx.HTTPStatusError("denied", request=None, response=httpx.Response(403))
    limited = httpx.HTTPStatusError("limited", request=None, response=httpx.Response(429))
    embed = AsyncMock(side_effect=[[3, 0], denied, limited, [4, 3]])
    monkeypatch.setattr(scores, "embed", embed)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(scores.measure(path))
    assert "fixture" not in path.read_text()
    assert asyncio.run(scores.measure(path)) == {pair: 0.8}
    assert [call.args[-1] for call in embed.await_args_list] == [pair[0], pair[1], pair[1], pair[1]]
    asyncio.sleep.assert_awaited_once_with(60)


@pytest.mark.parametrize("intent_score, winner", [(0.95, "B"), (0.951, "A")])
def test_zero_wrong_hits_before_recall(capsys, intent_score, winner):
    # With all paraphrases above both cutoffs, B has better recall. One wrong hit disqualifies it.
    sample = {(a, b): 0.9 if category == "Intent" else 1.0 for category, a, b in scores.cases()}
    sample[scores.NEAR_MISSES["Intent"][0]] = intent_score
    scores.report(sample)
    output = capsys.readouterr().out
    assert f"Choose {winner}" in output
    assert "A had 7 correct hits and 0 wrong hits" in output
    assert f"B had 30 correct hits and {1 if winner == 'A' else 0} wrong hits" in output
    assert output.count(" | Paraphrase | ") == 30
