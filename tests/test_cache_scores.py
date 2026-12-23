"""Offline checks for the live Gemini benchmark."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import cache_scores as scores
from tomato import control


def test_team_defaults():
    assert control.Settings().cache_threshold == 0.95
    assert control.Team(name="eval", **control.EvalOptions().model_dump()).cache_threshold == 0.95


def test_published_table():
    report = Path(__file__).parents[1] / "docs" / "CACHE_SCORES.md"
    rows = [line.strip("| ").split(" | ") for line in report.read_text(encoding="utf8").splitlines()
            if line.startswith("| ") and line[2].isdigit()]
    for i, (row, case) in enumerate(zip(rows, scores.cases(), strict=True), 1):
        category, a, b = case
        assert row[:4] == [str(i), category, a, b]
        score = float(row[4])
        assert -1 <= score <= 1
        assert row[5:] == ["hit" if hit else "miss" for hit in scores.decisions(a, b, score)]
    correct = [row for row in rows if row[1] == "Paraphrase"]
    assert [sum(row[i] == "hit" for row in correct) for i in (5, 6)] == [6, 9]
    assert all(row[5:] == ["miss", "miss"] for row in rows if row not in correct)
    assert [row[0] for row in rows if row not in correct and float(row[4]) > 0.95
            and scores.fact_sets(row[2]) == scores.fact_sets(row[3])] == ["58"]


def test_interrupted_run(tmp_path, monkeypatch):
    pair = scores.NEAR_MISSES["Intent"][0]
    monkeypatch.setattr(scores, "cases", lambda: [("Intent", *pair)])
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
def test_zero_wrong_hits_before_recall(capsys, monkeypatch, intent_score, winner):
    # A hypothetical negative with equal normalized content tests the selection rule.
    pairs = [("Paraphrase", *scores.PARAPHRASES[0]), ("Intent", "Show prices", "Show price")]
    monkeypatch.setattr(scores, "cases", lambda: pairs)
    scores.report({pairs[0][1:]: 0.97, pairs[1][1:]: intent_score})
    output = capsys.readouterr().out
    assert f"Choose {winner}" in output
    assert "A had 0 correct and 0 wrong" in output
    assert f"B had 1 correct and {int(winner == 'A')} wrong" in output
