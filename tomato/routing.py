"""One web event loop owns the rolling measurements and provider probes."""

from collections import deque
from dataclasses import dataclass, field
from statistics import mean
from time import monotonic

from .config import ENDPOINTS, MODELS, QUALITY_ORDER, prices

FAILURES = 3
WINDOW = 60
COOLDOWN = 30
LATENCY_WINDOW = 300


@dataclass
class Breaker:
    failures: deque = field(default_factory=deque)
    probe_at: float | None = None
    probing: bool = False
    generation: int = 0


def initialize(state):
    state.breakers = {provider: Breaker() for provider in ENDPOINTS}
    state.latencies = {model: deque(maxlen=20) for model in MODELS}


def status(breaker):
    now = monotonic()
    while breaker.failures and breaker.failures[0] <= now - WINDOW:
        breaker.failures.popleft()
    if breaker.probe_at is None:
        return "closed"
    return "open" if now < breaker.probe_at else "half-open"


def finish(breaker, generation, success):
    # Late replies from before a trip must not decide the outcome of a newer probe.
    if generation != breaker.generation:
        return
    breaker.probing = False
    if success is None:  # Client cancellation or a local error releases the probe.
        return
    if success:
        if breaker.probe_at is not None:
            breaker.probe_at = None
            breaker.failures.clear()
            breaker.generation += 1
        return
    status(breaker)
    now = monotonic()
    breaker.failures.append(now)
    if breaker.probe_at is not None or len(breaker.failures) >= FAILURES:
        breaker.probe_at = now + COOLDOWN
        breaker.generation += 1


def latency(samples):
    cutoff = monotonic() - LATENCY_WINDOW
    while samples and samples[0][0] <= cutoff:
        samples.popleft()
    return mean(duration for _, duration in samples) if samples else float("inf")


def rank(state, requested, policy):
    models = sorted(MODELS, key=lambda m: sum(prices(m)))
    if policy == "gemini_first":
        models.sort(key=lambda m: MODELS[m][0] != "gemini")
    elif policy == "fastest":
        models.sort(key=lambda m: (MODELS[m][0] != "groq", latency(state.latencies[m])))
    elif policy == "best_quality":
        models = list(QUALITY_ORDER)
    if requested in MODELS:
        models.insert(0, requested)
    # A provider outage should not send the retry budget to a sibling model.
    candidates = {}
    for model in models:
        candidates.setdefault(MODELS[model][0], model)
    return candidates
