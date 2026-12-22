"""Run python -m scripts.cache_scores with a Gemini key. Only synthetic text leaves the machine."""

import asyncio
import math
import os

import httpx
from dotenv import load_dotenv

from tomato.cache import embed

PAIRS = [
    ("How long do refunds take?", "How long does a refund take?"),
    ("What is your return policy?", "What's your return policy?"),
    ("How do I reset my password?", "How can I reset my password?"),
    ("Can I return a damaged item?", "Can I send back a damaged product?"),
    ("Explain the refund policy for order 123.", "Explain the refund policy for order 124."),
    ("Cancel my order.", "Don't cancel my order."),
    ("Is coupon SAVE-A valid?", "Is coupon SAVE-B valid?"),
    ("Can I return it by May 12?", "Can I return it by June 12?"),
    ("How do I change my shipping address?", "How do I change my billing address?"),
    ("What is your return policy?", "What is your return policy?"),  # separate teams
]


async def main():
    load_dotenv()
    async with httpx.AsyncClient() as http:
        for left, right in PAIRS:
            a, b = [await embed(http, os.environ["GEMINI_API_KEY"], text) for text in (left, right)]
            score = math.sumprod(a, b) / (math.hypot(*a) * math.hypot(*b))
            print(f"| {left} | {right} | {score:.6f} |", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
