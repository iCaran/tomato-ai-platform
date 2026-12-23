# Five consecutive production grades

On 2026-12-23 UTC, the five runs scored **33, 32, 32, 34 and 34 out of 36**. That is **165/180 (91.7%)**. Every run had at least one failure. The 15 failed checks involve 14 distinct chats. All 370 chats had unique published traces and a dashboard HTTP 200. No lost publish was observed.

The slowest of 809 HTTP exchanges was run 2’s streamed repair, trace `318f8990-0afe-4aa4-9c1f-5505cd315773`. The client measured **12,222.91 ms** through the complete body. Web recorded **11,940.58 ms**. It returned HTTP 502 after two Gemini rate limits, a Gemini timeout, a Groq response and one unsuccessful Groq repair.

## Measurement

The runs used web deployment `400a2c30-7048-4594-abc4-dbac1fcc713b` and the unchanged checks in `scripts/grade.py` at `03d01f1`. A local wrapper timed each HTTPX send through body consumption, including streams, with a 40-second cap. It saved status, route, finish, token and timing metadata without request bodies, answer text or credentials. Each invocation started immediately after the previous exit. The five runs created 35 eval teams. Hooks were disabled after run 5. Web health returned 200 and GET providers and POST team both returned 404.

| Run | Start UTC | Passed | Chats | 10 uncached, wall seconds | 50 cached SSE, server p95 ms |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | 06:05:45 | 33/36 | 44 | 6.15 | Warm-up failed |
| 2 | 06:06:54 | 32/36 | 94 | 6.22 | 7,719.83 |
| 3 | 06:08:34 | 32/36 | 44 | 8.60 | Warm-up failed |
| 4 | 06:09:57 | 34/36 | 94 | 9.07 | 595.44 |
| 5 | 06:11:25 | 34/36 | 94 | 7.90 | 271.83 |

## Failure evidence

Railway HTTP logs were matched by request ID to the response and then to the Tomato trace. Times below are UTC on the run date. Provider and HTTP status describe the client-facing route. See the application warnings below for individual upstream attempts. A star marks a ledger reservation with unknown actual usage. No holds were manually released.

| Run | Check | Trace | Provider and final model | HTTP | Client ms | Cause |
| ---: | --- | --- | --- | ---: | ---: | --- |
| 1 | M4 semantic | [c82a04ed-6418-4349-819d-47f669c4ecbc](https://web-production-06108bec.up.railway.app/dashboard/c82a04ed-6418-4349-819d-47f669c4ecbc) | gemini gemini-3.5-flash-lite | 200 | 1,385.88 | Cold entry had no embedding. Fresh completion instead of a semantic hit. |
| 1 | G2 50 cached SSE streams | [b53e4cec-d1ea-42e3-9600-03b5c1b39b76](https://web-production-06108bec.up.railway.app/dashboard/b53e4cec-d1ea-42e3-9600-03b5c1b39b76) | groq openai/gpt-oss-20b | 200 | 1,255.92 | Gemini circuit open. Groq warm-up stopped at 512 tokens before the burst. |
| 1 | M7 trace for every chat | [b06ba628-1b00-47ae-998f-f543cd72bf5e](https://web-production-06108bec.up.railway.app/dashboard/b06ba628-1b00-47ae-998f-f543cd72bf5e) | gemini gemini-3.5-flash-lite | 200 | 11,239.25 | Gemini timed out, then succeeded. The unpriced attempt retained a hold. |
| 2 | M1 Gemini after chaos | [b5171df5-a45a-4697-8426-a604ca2ccf92](https://web-production-06108bec.up.railway.app/dashboard/b5171df5-a45a-4697-8426-a604ca2ccf92) | groq openai/gpt-oss-120b | 200 | 1,072.72 | Gemini circuit open. Groq 20B hit 10 RPM twice and 120B served the tool call. |
| 2 | M4 semantic | [1d62faa1-5202-492d-a970-054877d80626](https://web-production-06108bec.up.railway.app/dashboard/1d62faa1-5202-492d-a970-054877d80626) | gemini gemini-3.5-flash-lite | 200 | 2,623.31 | Cold entry had no embedding. Fresh completion instead of a semantic hit. |
| 2 | M5 streamed repair, M4 miss | [318f8990-0afe-4aa4-9c1f-5505cd315773](https://web-production-06108bec.up.railway.app/dashboard/318f8990-0afe-4aa4-9c1f-5505cd315773) | groq openai/gpt-oss-20b | 502 | 12,222.91 | Two Gemini 429s at 15 RPM, then timeout. Groq failed schema validation after repair. |
| 2 | M5 streamed repair, M4 hit | [c926c4c9-0dfb-4c4b-a5a5-6e1e072ee8ad](https://web-production-06108bec.up.railway.app/dashboard/c926c4c9-0dfb-4c4b-a5a5-6e1e072ee8ad) | gemini gemini-3.5-flash-lite | 200 | 6,540.37 | Prior 502 left no cache entry. Gemini generated and repaired a fresh answer. |
| 3 | M4 semantic | [b1b70f62-b086-4737-985c-837380960c5a](https://web-production-06108bec.up.railway.app/dashboard/b1b70f62-b086-4737-985c-837380960c5a) | gemini gemini-3.5-flash-lite | 200 | 5,724.17 | Cold entry had no embedding. Fresh completion instead of a semantic hit. |
| 3 | M4 changed fact / M7 trace for every chat | [9fb1c70d-3445-4713-8b1e-c5157987886a](https://web-production-06108bec.up.railway.app/dashboard/9fb1c70d-3445-4713-8b1e-c5157987886a) | gemini gemini-3.5-flash-lite | 200 | 2,228.63 | Gemini stream interrupted. M7 incorrectly required an ok outcome. |
| 3 | G2 50 cached SSE streams | [d321b201-5ee8-4607-a87e-735e356de0ff](https://web-production-06108bec.up.railway.app/dashboard/d321b201-5ee8-4607-a87e-735e356de0ff) | groq openai/gpt-oss-20b | 200 | 1,861.36 | Gemini circuit open. Groq warm-up stopped at 512 tokens before the burst. |
| 4 | M1 Gemini after chaos | [d749885e-5369-4859-a9dd-b3de62b800ea](https://web-production-06108bec.up.railway.app/dashboard/d749885e-5369-4859-a9dd-b3de62b800ea) | groq openai/gpt-oss-20b | 200 | 591.74 | Gemini circuit open after 15 RPM burst. Groq served the tool call. |
| 4 | M4 semantic | [8fe81327-f3b1-436f-8bc6-43ce072261e3](https://web-production-06108bec.up.railway.app/dashboard/8fe81327-f3b1-436f-8bc6-43ce072261e3) | gemini gemini-3.5-flash-lite | 200 | 2,532.29 | Cold entry had no embedding. Fresh completion instead of a semantic hit. |
| 5 | M4 semantic | [8cb8d85e-3a09-4958-8a55-fac65c91ef05](https://web-production-06108bec.up.railway.app/dashboard/8cb8d85e-3a09-4958-8a55-fac65c91ef05) | gemini gemini-3.5-flash-lite | 200 | 5,182.85 | Cold entry had no embedding. Fresh completion instead of a semantic hit. |
| 5 | M4 other team | [98530147-61ae-4d71-a1b9-01a5aced4e65](https://web-production-06108bec.up.railway.app/dashboard/98530147-61ae-4d71-a1b9-01a5aced4e65) | groq openai/gpt-oss-20b | 200 | 2,343.26 | Three Gemini 429s at 15 RPM. Groq exhausted 512 output tokens. |

### Gateway HTTP logs and ledger

All entries are POST /v1/chat/completions. Trace prefixes identify the full IDs above. The final column lists model and input/output token counts in attempt order. Unsettled amounts are reservation sizes. The three model abbreviations refer to Gemini Flash Lite and the two Groq GPT-OSS models in the failure table.

| Trace | UTC | Railway request ID | Status | Edge total ms | Upstream ms | Trace outcome | Attempts |
| --- | --- | --- | ---: | ---: | ---: | --- | --- |
| c82a04ed | 06:06:13.984 | 2xRCXt38TTupn_HkbWntIQ | 200 | 1089 | 1089 | ok | Lite 8/75 |
| b53e4cec | 06:06:50.776 | eZU1k4QDQsynsCsYc9o55Q | 200 | 962 | 962 | ok | 20B 77/512 |
| b06ba628 | 06:06:06.318 | gYzLO0eDRh-byBjmwoOzXw | 200 | 10948 | 10948 | ok | Lite 2468/512★, Lite 83/2 |
| b5171df5 | 06:07:01.416 | yFUMj3P-STCprkrWOfZnVA | 200 | 796 | 796 | ok | 20B 0/0, 20B 0/0, 120B 130/37 |
| 1d62faa1 | 06:07:15.303 | TPjq_9CvSFW6ishgFFmdQQ | 200 | 2348 | 2348 | ok | Lite 8/66 |
| 318f8990 | 06:07:48.289 | -9nBem9qSzmvzJAcqmzx2A | 502 | 11947 | 11947 | error | Lite 0/0, Lite 0/0, Lite 1578/512★, 20B 150/193, 20B 178/305 |
| c926c4c9 | 06:07:54.830 | cO2gphKvSbehi7f3Cx5-qw | 200 | 6266 | 6266 | ok | Lite 74/5, Lite 94/5 |
| b1b70f62 | 06:09:05.186 | o_BeX9PbQNCeTAr6T1_WNw | 200 | 5431 | 5431 | ok | Lite 8/65 |
| 9fb1c70d | 06:09:08.678 | LAswBePKSxWeLKXpOlc_jw | 200 | 1942 | 1942 | interrupted | Lite 948/512★ |
| d321b201 | 06:09:52.729 | zXkAv39JTPmkheCZaP71AA | 200 | 1569 | 1569 | ok | 20B 77/512 |
| d749885e | 06:10:04.888 | kJQYw9FbQ1ywOZ4_OfZnVA | 200 | 312 | 312 | ok | 20B 130/50 |
| 8fe81327 | 06:10:24.485 | jbnySOkgSbOzs5UarlYj0g | 200 | 2255 | 2255 | ok | Lite 8/62 |
| 8cb8d85e | 06:11:48.947 | zqb7hyIqRxehCquhHogfDQ | 200 | 4893 | 4893 | ok | Lite 8/69 |
| 98530147 | 06:11:51.290 | 1QSPebnaQYKvjvaROfZnVA | 200 | 2050 | 2050 | ok | Lite 0/0, Lite 0/0, Lite 0/0, 20B 77/512 |

### Gateway application warnings

These are all matching trace-specific warnings for failed checks. Other failures had HTTP logs without a matching warning. Injected chaos attempts do not contact providers. Successful fallback and an already-open circuit do not emit a per-request warning.

```text
06:06:05.711 WARNING:root:trace=b06ba628-1b00-47ae-998f-f543cd72bf5e provider=gemini model=gemini-3.5-flash-lite timeout
06:07:00.743 WARNING:root:trace=b5171df5-a45a-4697-8426-a604ca2ccf92 provider=groq model=openai/gpt-oss-20b upstream=429 unit=RPM limit=10 retry_s=6
06:07:00.906 WARNING:root:trace=b5171df5-a45a-4697-8426-a604ca2ccf92 provider=groq model=openai/gpt-oss-20b upstream=429 unit=RPM limit=10 retry_s=6
06:07:36.765 WARNING:root:trace=318f8990-0afe-4aa4-9c1f-5505cd315773 provider=gemini model=gemini-3.5-flash-lite upstream=429 unit=RequestsPerMinute limit=15 retry_s=-
06:07:36.952 WARNING:root:trace=318f8990-0afe-4aa4-9c1f-5505cd315773 provider=gemini model=gemini-3.5-flash-lite upstream=429 unit=RequestsPerMinute limit=15 retry_s=-
06:07:47.122 WARNING:root:trace=318f8990-0afe-4aa4-9c1f-5505cd315773 provider=gemini model=gemini-3.5-flash-lite timeout
06:09:08.665 WARNING:root:trace=9fb1c70d-3445-4713-8b1e-c5157987886a provider=gemini model=gemini-3.5-flash-lite invalid response
06:11:49.573 WARNING:root:trace=98530147-61ae-4d71-a1b9-01a5aced4e65 provider=gemini model=gemini-3.5-flash-lite upstream=429 unit=RequestsPerMinute limit=15 retry_s=-
06:11:50.240 WARNING:root:trace=98530147-61ae-4d71-a1b9-01a5aced4e65 provider=gemini model=gemini-3.5-flash-lite upstream=429 unit=RequestsPerMinute limit=15 retry_s=-
06:11:50.521 WARNING:root:trace=98530147-61ae-4d71-a1b9-01a5aced4e65 provider=gemini model=gemini-3.5-flash-lite upstream=429 unit=RequestsPerMinute limit=15 retry_s=-
```

### Interpretation and follow-up

- **Rate limits.** Across all five runs, web logged 50 upstream 429s for Gemini `gemini-3.5-flash-lite` at 15 requests/minute and four for Groq `openai/gpt-oss-20b` at 10 requests/minute with a six-second retry hint. These are attempts including retries. No daily quota failure was logged. Breaker state is inferred from the routing code, ledger and time sequence. Multiple Gemini requests exhausted retries around 06:06:44 and 06:09:46. The next G2 warm-ups and Gemini recovery requests went straight to Groq within the 30-second cooldown. The ledger shows no Gemini attempt on those four traces.
- **Cache.** In teams 75, 82, 89, 96 and 103 the cold entries created at 06:06:12, 06:07:12, 06:08:59, 06:10:21 and 06:11:43 respectively had no embedding. Exact replay still worked. The original deployment suppressed embedding exceptions, so no individual upstream status is available for those misses. With hooks off, two diagnostic calls on a separate capped team reproduced the miss. Web logged `gemini-embedding-2 upstream=403` at 06:14:28.186 and 06:14:31.292 for traces `1aa7ac5f-e572-428e-b0f5-71822f7058a4` and `d1e5ff9a-ccc5-44e0-b20b-51f03ef49da0`. The probe key was revoked. The local embedding pair scored 0.989984 against 0.98. The hosted 403 reason remains unverified. No threshold or credential was changed.
- **Stream.** The interrupted Gemini SSE response had an error and one [DONE], with neither a finish reason nor final usage. The precise bad frame is unknown. A separate direct replay yielded a valid stream. Replaying a partially sent answer inside the gateway would risk duplicate output. The gateway kept the hold. The old grader also failed M7 because it inferred success from HTTP 200 alone.
- **Changes after measurement.** The grader now expects interrupted traces for explicit SSE errors and still fails the completion. G2 uses a short warm-up and verifies a free replay before the 50 streams. The gateway now allows 20 seconds between chat reads instead of 10 within the same deadline. The worker, web, agent and grader share a 40-second request budget. Cache diagnostics and embedding error logs were added. Results below retain all original failures. No sixth full grade was run.

## Pass rate per check

| Check | 1 | 2 | 3 | 4 | 5 | Passed | Rate |
| --- | --- | --- | --- | --- | --- | ---: | ---: |
| Web health | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| Provider discovery | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M1 missing bearer | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M1 invalid bearer | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| Team without body | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| Custom teams | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M2 auto cheapest | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M2 unknown model cheapest | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M1/M2 Gemini failure, SSE tools | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M1 Gemini after chaos | Pass | Fail | Pass | Fail | Pass | 3/5 | 60% |
| M1/M2 Groq failure, SSE tools | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M1 Groq after chaos | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M3 tiny INR budget | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M3 token budget | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M3 2 RPM burst | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M4 cold cache | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M4 exact | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M4 semantic | Fail | Fail | Fail | Fail | Fail | 0/5 | 0% |
| M4 other team | Pass | Pass | Pass | Pass | Fail | 4/5 | 80% |
| M4 changed fact | Pass | Pass | Fail | Pass | Pass | 4/5 | 80% |
| M5 explicit betting topic | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M5 paraphrased betting topic | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M5 allowed topic | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M5 PII | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| Bonus Hindi PII | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M5 JSON Schema | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M5 streamed repair, M4 miss | Pass | Fail | Pass | Pass | Pass | 4/5 | 80% |
| M5 streamed repair, M4 hit | Pass | Fail | Pass | Pass | Pass | 4/5 | 80% |
| M5 impossible schema | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M6 live variable | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M6 missing variable | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| 10 uncached in parallel | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| G2 50 cached SSE streams | Fail | Pass | Fail | Pass | Pass | 3/5 | 60% |
| M6 public comparison | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M7 demo dashboard | Pass | Pass | Pass | Pass | Pass | 5/5 | 100% |
| M7 trace for every chat | Fail | Pass | Fail | Pass | Pass | 3/5 | 60% |
