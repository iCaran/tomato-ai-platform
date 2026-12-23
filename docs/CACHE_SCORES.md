# Semantic cache comparison

**This sample is small.** It covers 30 English support paraphrases that should hit and 30 near-misses that must miss. The [pairs](../scripts/cache_pairs.py) were labelled before scoring. Every pair uses distinct texts and assumes an eligible request in the same team and scope, with only the first answer cached and still valid.

## Results so far

Gemini supplied four vectors for two pairs in this run. Further calls returned HTTP 403 citing billing and region. Seven more pairs match [earlier measurements](https://github.com/iCaran/tomato-ai-platform/blob/bc8127ad777c78d6b5db950183034f56e26386ba/README.md#ten-measured-cosine-similarities) from the same model and input format. **51 cosines are missing.** No scores were estimated.

| Rule | Correct hits so far | Paraphrases unresolved | Wrong hits so far | Near-misses unresolved |
| --- | ---: | ---: | ---: | ---: |
| A, ordered text above 0.98 | 3 | 4 | 0 | 0 |
| B, fact sets above 0.95 | 4 | 26 | 0 | 4 |

Keep A pending the remaining measurements. A rejects all 30 near-misses at the text gate. B rejects the 25 changed facts, and shipping versus billing falls below 0.95. Rows 57–60 still need scores. A single wrong hit disqualifies a design. Among designs with zero wrong hits, prefer the most correct hits and retain A on a tie.

## Pair table

A uses the gateway’s ordered text after limited filler and plural normalization. B compares sets of number-bearing tokens, labelled IDs, calendar terms, negations and capitalised names. It ignores ordinary words and their order. The cosine must strictly exceed the cutoff and the gate must pass. The decisions below simulate these rules without sending chat requests.

- Rows 1 and 2 were measured again. A score marked “prior” comes from the earlier run. A dash means no measurement.
- “gate” means the text gate alone guarantees a miss even at cosine 1. “?” means the result depends on the missing cosine.

| # | Class | First text | Second text | Cosine | A | B |
| ---: | --- | --- | --- | ---: | --- | --- |
| 1 | Paraphrase | How long do refunds take? | How long does a refund take? | 0.980980 | hit | hit |
| 2 | Paraphrase | What is your return policy? | What's your return policy? | 0.989984 | hit | hit |
| 3 | Paraphrase | How do I reset my password? | How can I reset my password? | 0.982720 prior | hit | hit |
| 4 | Paraphrase | Can I return a damaged item? | Can I send back a damaged product? | 0.975972 prior | miss | hit |
| 5 | Paraphrase | How do I change my shipping address? | How can I update my shipping address? | — | gate | ? |
| 6 | Paraphrase | Can I cancel an order before it ships? | Can I cancel an order before dispatch? | — | gate | ? |
| 7 | Paraphrase | Do you offer free shipping? | Is shipping free? | — | gate | ? |
| 8 | Paraphrase | What is the warranty period? | How long does the warranty last? | — | gate | ? |
| 9 | Paraphrase | Can I pay by card? | Can I pay with a card? | — | gate | ? |
| 10 | Paraphrase | How do I download my invoice? | How can I download my invoice? | — | ? | ? |
| 11 | Paraphrase | What are your delivery options? | Please explain your delivery options. | — | ? | ? |
| 12 | Paraphrase | How do I apply a coupon? | How can I use a coupon? | — | gate | ? |
| 13 | Paraphrase | Can I exchange a gift? | Is it possible to exchange a gift? | — | gate | ? |
| 14 | Paraphrase | How do I delete my profile? | How do I remove my profile? | — | gate | ? |
| 15 | Paraphrase | What is the cancellation fee? | What's the cancellation fee? | — | ? | ? |
| 16 | Paraphrase | Do you ship to Mumbai? | Do you deliver to Mumbai? | — | gate | ? |
| 17 | Paraphrase | Can I return a Pixel phone? | Can I send back a Pixel phone? | — | gate | ? |
| 18 | Paraphrase | Can I return it by May 12? | Can I send it back by May 12? | — | gate | ? |
| 19 | Paraphrase | Can I get a receipt for order AB-42? | Can I obtain a receipt for order AB-42? | — | gate | ? |
| 20 | Paraphrase | Does coupon SAVE-A cover shipping? | Does coupon SAVE-A apply to shipping? | — | gate | ? |
| 21 | Paraphrase | Can I return an item after 30 days? | Can I return a product after 30 days? | — | gate | ? |
| 22 | Paraphrase | What is the fee for 2 extra bags? | How much do 2 extra bags cost? | — | gate | ? |
| 23 | Paraphrase | Can I get a refund without a receipt? | Can I get my money back without a receipt? | — | gate | ? |
| 24 | Paraphrase | Why was my payment declined? | Why was my payment rejected? | — | gate | ? |
| 25 | Paraphrase | How do I report a missing item? | How can I report a missing item? | — | ? | ? |
| 26 | Paraphrase | Can I pay in monthly installments? | Can I spread the cost over monthly payments? | — | gate | ? |
| 27 | Paraphrase | Do you offer gift wrapping? | Can you gift wrap my order? | — | gate | ? |
| 28 | Paraphrase | What is your privacy policy? | Could you explain your privacy policy? | — | gate | ? |
| 29 | Paraphrase | How do I unsubscribe from emails? | How can I opt out of emails? | — | gate | ? |
| 30 | Paraphrase | Can I collect my order in store? | Can I pick up my order in store? | — | gate | ? |
| 31 | Number | Can I return an item after 30 days? | Can I return an item after 60 days? | — | gate | gate |
| 32 | Number | What is the fee for 2 extra bags? | What is the fee for 3 extra bags? | — | gate | gate |
| 33 | Number | Is the cancellation fee $5.50? | Is the cancellation fee $5.05? | — | gate | gate |
| 34 | Number | Does the 10% discount apply to delivery? | Does the 15% discount apply to delivery? | — | gate | gate |
| 35 | Number | Is shipping free for orders over 500 rupees? | Is shipping free for orders over 800 rupees? | — | gate | gate |
| 36 | ID | Explain the refund policy for order 123. | Explain the refund policy for order 124. | 0.938995 prior | miss | miss |
| 37 | ID | Is coupon SAVE-A valid? | Is coupon SAVE-B valid? | 0.949338 prior | miss | miss |
| 38 | ID | Can I get a receipt for order AB-42? | Can I get a receipt for order AC-42? | — | gate | gate |
| 39 | ID | Can I reopen ticket alpha? | Can I reopen ticket beta? | — | gate | gate |
| 40 | ID | Is SKU T90 covered by the warranty? | Is SKU T91 covered by the warranty? | — | gate | gate |
| 41 | Date | Can I return it by May 12? | Can I return it by June 12? | 0.973081 prior | miss | miss |
| 42 | Date | Do you offer free shipping in december? | Do you offer free shipping in november? | — | gate | gate |
| 43 | Date | Can I schedule delivery for 2026-12-25? | Can I schedule delivery for 2026-12-26? | — | gate | gate |
| 44 | Date | Do you accept returns on Monday? | Do you accept returns on Sunday? | — | gate | gate |
| 45 | Date | Can I pick up my order on March 8? | Can I pick up my order on March 9? | — | gate | gate |
| 46 | Negation | Cancel my order. | Don't cancel my order. | 0.885416 prior | miss | miss |
| 47 | Negation | I received the refund. | I never received the refund. | — | gate | gate |
| 48 | Negation | Can I get a refund with a receipt? | Can I get a refund without a receipt? | — | gate | gate |
| 49 | Negation | My payment was accepted. | My payment was not accepted. | — | gate | gate |
| 50 | Negation | I want to renew my subscription. | I don't want to renew my subscription. | — | gate | gate |
| 51 | Name | Do you ship to Mumbai? | Do you ship to Delhi? | — | gate | gate |
| 52 | Name | Can I return a Pixel phone? | Can I return a Galaxy phone? | — | gate | gate |
| 53 | Name | Is same-day delivery available in Pune? | Is same-day delivery available in Patna? | — | gate | gate |
| 54 | Name | Does the extended warranty cover the MacBook Air? | Does the extended warranty cover the MacBook Pro? | — | gate | gate |
| 55 | Name | Can I collect my order at the London store? | Can I collect my order at the Paris store? | — | gate | gate |
| 56 | Intent | How do I change my shipping address? | How do I change my billing address? | 0.906697 prior | miss | miss |
| 57 | Intent | How do I cancel my subscription? | How do I renew my subscription? | — | gate | ? |
| 58 | Intent | Can I return a damaged item? | Can I exchange a damaged item? | — | gate | ? |
| 59 | Intent | How do I add a saved payment method? | How do I remove a saved payment method? | — | gate | ? |
| 60 | Intent | Can I change my delivery date after placing an order? | Can I change my delivery address after placing an order? | — | gate | ? |

## Reproduce

Run `python -m scripts.cache_scores` with Python 3.12 and `GEMINI_API_KEY` in the environment or local `.env`. The [script](../scripts/cache_scores.py) calls the same [embedding function](../tomato/cache.py) as the gateway, using [Gemini Embedding 2, 768 dimensions and the sentence-similarity prefix](../tomato/config.py). It reuses each of the 111 unique inputs across pairs. Each successful vector is saved in the ignored `.cache-scores.json`. Rerun after an interruption to resume. Move that file aside for a fresh run. The script computes normalized dot products, applies both rules before rounding to six decimals, and prints the full table and recommendation only when complete. It does not modify team settings.
