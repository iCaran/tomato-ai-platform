# Build log

## Repository setup

- **Built** — Added `.env` to `.gitignore` first, then recorded the spec, repository rules and ordered delivery plan. No application code was added.
- **Decisions** — Schedule deployment in M1 so hosting and provider issues surface early. Give every mandatory milestone a live check because only deployed behavior counts. Leave extras until all eight pass.
- **Problems and fixes** — The sandbox blocked Git from writing its index. Staging the five setup files with approval worked.
- **Checks run** — Git confirmed that `.env` is ignored. Documentation checks passed for contract fields, candidate model names, milestone order, eight live check sections and local file links.
- **Still unverified** — Provider names, prices and API behavior are scheduled for M1. There is no application to test or deploy yet.
- **What to check yourself** — Compare the contract in [SPEC.md](SPEC.md) with the grading brief, especially the chaos header, eval flag and `"auto"` routing.
