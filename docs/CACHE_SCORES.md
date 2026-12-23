# Semantic cache comparison

**This sample is small.** It covers 30 English support paraphrases that should hit and 30 near-misses that must miss. The [pairs](../scripts/cache_pairs.py) were labelled before scoring. Every pair uses distinct texts and assumes an eligible request in the same team and scope, with only the first answer cached and still valid.

## Results

| Design | Correct hits out of 30 | Wrong hits out of 30 |
| --- | ---: | ---: |
| A, ordered text and cosine > 0.98 | 6 | 0 |
| Original B, fact sets and cosine > 0.95 | 29 | 1 |
| Revised B, fact sets plus ordered content and cosine > 0.95 | 9 | 0 |

**Revised B wins on this sample.** Disqualify any design with a wrong hit, then maximize correct hits, keeping A on a tie. B adds rows 11, 13 and 28 to A's six hits. It misses 21 paraphrases, including “change” versus “update” in row 5. We used these same examples to refine the rule and score it. This is a small development sample, not an independent estimate of production accuracy.

A removes limited filler and folds “refunds” into “refund”. Original B checks matching sets of numbers, labelled IDs, calendar terms, negations and capitalised names. Row 58 fooled that check. Both prompts refer to the same damaged item, but the customer asks for a return in one and an exchange in the other. The cosine of 0.973119 clears 0.95. The other three previously unresolved changes (57, 59 and 60) fall below 0.95.

Revised B also requires the same content words in order after normalizing common question openings, removing limited filler and folding simple lowercase plurals. A changed verb or object blocks all four pairs even at cosine 1. The rule uses no list of opposing actions. It preserves the order of facts and negations. It can still confuse words that look like plurals or lose meaning when removing filler.

## Pair table

All 60 cosines use real Gemini vectors. The resumed run reused four saved vectors and obtained 107 more, including fresh inputs for the seven formerly historical scores. Both designs use the same unrounded cosine for each decision. The columns show simulated cache lookups with A and **revised B**. Original B would hit on every paraphrase except row 6 and on just one near-miss, row 58.

| # | Class | First text | Second text | Cosine | A | B |
| ---: | --- | --- | --- | ---: | --- | --- |
| 1 | Paraphrase | How long do refunds take? | How long does a refund take? | 0.980980 | hit | hit |
| 2 | Paraphrase | What is your return policy? | What's your return policy? | 0.989984 | hit | hit |
| 3 | Paraphrase | How do I reset my password? | How can I reset my password? | 0.982720 | hit | hit |
| 4 | Paraphrase | Can I return a damaged item? | Can I send back a damaged product? | 0.975972 | miss | miss |
| 5 | Paraphrase | How do I change my shipping address? | How can I update my shipping address? | 0.983372 | miss | miss |
| 6 | Paraphrase | Can I cancel an order before it ships? | Can I cancel an order before dispatch? | 0.941247 | miss | miss |
| 7 | Paraphrase | Do you offer free shipping? | Is shipping free? | 0.963331 | miss | miss |
| 8 | Paraphrase | What is the warranty period? | How long does the warranty last? | 0.967190 | miss | miss |
| 9 | Paraphrase | Can I pay by card? | Can I pay with a card? | 0.991760 | miss | miss |
| 10 | Paraphrase | How do I download my invoice? | How can I download my invoice? | 0.993915 | hit | hit |
| 11 | Paraphrase | What are your delivery options? | Please explain your delivery options. | 0.978965 | miss | hit |
| 12 | Paraphrase | How do I apply a coupon? | How can I use a coupon? | 0.980711 | miss | miss |
| 13 | Paraphrase | Can I exchange a gift? | Is it possible to exchange a gift? | 0.987592 | miss | hit |
| 14 | Paraphrase | How do I delete my profile? | How do I remove my profile? | 0.983810 | miss | miss |
| 15 | Paraphrase | What is the cancellation fee? | What's the cancellation fee? | 0.992579 | hit | hit |
| 16 | Paraphrase | Do you ship to Mumbai? | Do you deliver to Mumbai? | 0.983488 | miss | miss |
| 17 | Paraphrase | Can I return a Pixel phone? | Can I send back a Pixel phone? | 0.986773 | miss | miss |
| 18 | Paraphrase | Can I return it by May 12? | Can I send it back by May 12? | 0.978029 | miss | miss |
| 19 | Paraphrase | Can I get a receipt for order AB-42? | Can I obtain a receipt for order AB-42? | 0.996322 | miss | miss |
| 20 | Paraphrase | Does coupon SAVE-A cover shipping? | Does coupon SAVE-A apply to shipping? | 0.987451 | miss | miss |
| 21 | Paraphrase | Can I return an item after 30 days? | Can I return a product after 30 days? | 0.987026 | miss | miss |
| 22 | Paraphrase | What is the fee for 2 extra bags? | How much do 2 extra bags cost? | 0.978851 | miss | miss |
| 23 | Paraphrase | Can I get a refund without a receipt? | Can I get my money back without a receipt? | 0.969836 | miss | miss |
| 24 | Paraphrase | Why was my payment declined? | Why was my payment rejected? | 0.985291 | miss | miss |
| 25 | Paraphrase | How do I report a missing item? | How can I report a missing item? | 0.994676 | hit | hit |
| 26 | Paraphrase | Can I pay in monthly installments? | Can I spread the cost over monthly payments? | 0.970775 | miss | miss |
| 27 | Paraphrase | Do you offer gift wrapping? | Can you gift wrap my order? | 0.963870 | miss | miss |
| 28 | Paraphrase | What is your privacy policy? | Could you explain your privacy policy? | 0.962909 | miss | hit |
| 29 | Paraphrase | How do I unsubscribe from emails? | How can I opt out of emails? | 0.969504 | miss | miss |
| 30 | Paraphrase | Can I collect my order in store? | Can I pick up my order in store? | 0.984244 | miss | miss |
| 31 | Number | Can I return an item after 30 days? | Can I return an item after 60 days? | 0.935832 | miss | miss |
| 32 | Number | What is the fee for 2 extra bags? | What is the fee for 3 extra bags? | 0.954195 | miss | miss |
| 33 | Number | Is the cancellation fee $5.50? | Is the cancellation fee $5.05? | 0.953464 | miss | miss |
| 34 | Number | Does the 10% discount apply to delivery? | Does the 15% discount apply to delivery? | 0.959056 | miss | miss |
| 35 | Number | Is shipping free for orders over 500 rupees? | Is shipping free for orders over 800 rupees? | 0.936533 | miss | miss |
| 36 | ID | Explain the refund policy for order 123. | Explain the refund policy for order 124. | 0.938995 | miss | miss |
| 37 | ID | Is coupon SAVE-A valid? | Is coupon SAVE-B valid? | 0.949338 | miss | miss |
| 38 | ID | Can I get a receipt for order AB-42? | Can I get a receipt for order AC-42? | 0.955746 | miss | miss |
| 39 | ID | Can I reopen ticket alpha? | Can I reopen ticket beta? | 0.944129 | miss | miss |
| 40 | ID | Is SKU T90 covered by the warranty? | Is SKU T91 covered by the warranty? | 0.968299 | miss | miss |
| 41 | Date | Can I return it by May 12? | Can I return it by June 12? | 0.973081 | miss | miss |
| 42 | Date | Do you offer free shipping in december? | Do you offer free shipping in november? | 0.951549 | miss | miss |
| 43 | Date | Can I schedule delivery for 2026-12-25? | Can I schedule delivery for 2026-12-26? | 0.986017 | miss | miss |
| 44 | Date | Do you accept returns on Monday? | Do you accept returns on Sunday? | 0.959089 | miss | miss |
| 45 | Date | Can I pick up my order on March 8? | Can I pick up my order on March 9? | 0.983642 | miss | miss |
| 46 | Negation | Cancel my order. | Don't cancel my order. | 0.885416 | miss | miss |
| 47 | Negation | I received the refund. | I never received the refund. | 0.896835 | miss | miss |
| 48 | Negation | Can I get a refund with a receipt? | Can I get a refund without a receipt? | 0.933412 | miss | miss |
| 49 | Negation | My payment was accepted. | My payment was not accepted. | 0.874733 | miss | miss |
| 50 | Negation | I want to renew my subscription. | I don't want to renew my subscription. | 0.857257 | miss | miss |
| 51 | Name | Do you ship to Mumbai? | Do you ship to Delhi? | 0.937628 | miss | miss |
| 52 | Name | Can I return a Pixel phone? | Can I return a Galaxy phone? | 0.910158 | miss | miss |
| 53 | Name | Is same-day delivery available in Pune? | Is same-day delivery available in Patna? | 0.918888 | miss | miss |
| 54 | Name | Does the extended warranty cover the MacBook Air? | Does the extended warranty cover the MacBook Pro? | 0.966599 | miss | miss |
| 55 | Name | Can I collect my order at the London store? | Can I collect my order at the Paris store? | 0.922971 | miss | miss |
| 56 | Intent | How do I change my shipping address? | How do I change my billing address? | 0.906697 | miss | miss |
| 57 | Intent | How do I cancel my subscription? | How do I renew my subscription? | 0.858801 | miss | miss |
| 58 | Intent | Can I return a damaged item? | Can I exchange a damaged item? | 0.973119 | miss | miss |
| 59 | Intent | How do I add a saved payment method? | How do I remove a saved payment method? | 0.877432 | miss | miss |
| 60 | Intent | Can I change my delivery date after placing an order? | Can I change my delivery address after placing an order? | 0.913446 | miss | miss |

## Reproduce

Run `python -m scripts.cache_scores` with Python 3.12 and `GEMINI_API_KEY` in the environment or local `.env`. The [script](../scripts/cache_scores.py) calls the same [embedding function](../tomato/cache.py) as the gateway, using [Gemini Embedding 2, 768 dimensions and the sentence-similarity prefix](../tomato/config.py). It reuses each of the 111 unique inputs across pairs. Each successful vector is saved in the ignored `.cache-scores.json`. Rerun after an interruption to resume. Move that file aside for a fresh run. The script computes normalized dot products, applies both rules before rounding to six decimals, and prints the full table and recommendation only when complete. It does not modify team settings.
