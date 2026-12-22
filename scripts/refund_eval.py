"""Install a fixed synthetic support dataset and submit one paid comparison."""
import os

import httpx
from dotenv import load_dotenv

NAME = "refund-intent"
DATASET = "refund-messages-20"
CASES = [
    ("You forgot the two garlic breads. Can I get that part back?", "missing_item"),
    ("It says handed over but nobody came to my door.", "not_delivered"),
    ("I ordered paneer and got chicken instead!", "wrong_item"),
    ("I've got two completed UPI debits for one dinner.", "billing"),
    ("It's been five working days since you approved my refund. Any update?", "refund_status"),
    ("Can you tell the rider to use the side gate?", "other"),
    ("The seal was broken and half the soup leaked out.", "quality"),
    ("Please stop the order, I used my office address by mistake.", "cancel"),
    ("My fries were cold and soggy when they arrived.", "quality"),
    ("The courier was late but the meal is fine, just sending feedback.", "other"),
    ("No parcel here. The photo shows a different building.", "not_delivered"),
    ("I cancelled yesterday. Where is the money you said was on its way?", "refund_status"),
    ("Got the combo but there's no drink in the bag.", "missing_item"),
    ("Why was the full price taken when the checkout showed a discount?", "billing"),
    ("Mera order cancel kar do please, ab nahi chahiye.", "cancel"),
    ("You sent a small pizza instead of the large I paid for.", "wrong_item"),
    ("Don't cancel it. How much longer will it take?", "other"),
    ("The whole order is missing, even the security guard checked.", "not_delivered"),
    ("The milk smells sour. I'd like my money back.", "quality"),
    ("Your app says refunded but my bank has no record of it.", "refund_status"),
]
LABELS = "missing_item, not_delivered, wrong_item, billing, refund_status, quality, cancel, other"
TEMPLATES = [
    f"Classify this customer message. Reply with one label only: {LABELS}.\nMessage: {{message}}",
    f"Choose one support intent. Output only one of: {LABELS}. "
    "Use missing_item for a partial order, not_delivered for no delivery, wrong_item for a substitution, "
    "quality for condition or safety, billing for a charge discrepancy, refund_status for tracking "
    "an existing refund, cancel for a request to stop an order and other for anything else. "
    "Prioritize what the customer wants now.\nMessage: {message}",
]


def seed(client):
    def call(method, path, data=None):
        r = client.request(method, "/api/admin/" + path, json=data)
        r.raise_for_status()
        return r.json() if r.content else None

    existing = next((p["versions"] for p in call("GET", "prompts") if p["name"] == NAME), [])
    if existing[:2] != TEMPLATES[:len(existing[:2])]:
        raise ValueError("Existing prompt differs from the example")
    for template in TEMPLATES[len(existing):]:
        call("POST", "prompts", dict(name=NAME, template=template))
    cases = [dict(variables={"message": m}, expected=e) for m, e in CASES]
    try:
        call("POST", "datasets", dict(name=DATASET, cases=cases))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 409 or call("GET", f"datasets/{DATASET}") != cases:
            raise
    team = next((t for t in call("GET", "teams") if t["name"] == "refund-evals"), None)
    if not team:
        team = call("POST", "teams", dict(name="refund-evals", rpm=120, cache_ttl=0, budget_inr=10))
        call("DELETE", f"teams/{team['id']}/keys/{team['key_id']}")
    return call("POST", "runs", dict(prompt=NAME, dataset=DATASET, team_id=team["id"]))


if __name__ == "__main__":
    load_dotenv()
    with httpx.Client(base_url=os.getenv("BASE_URL", "http://localhost:8000"), timeout=30,
                      headers={"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"]}) as client:
        print(seed(client))
