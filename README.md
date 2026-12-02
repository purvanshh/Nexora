# Nexora

An autonomous AI agent for back-office work: it reads a company inbox, enters invoices, files leave, answers payroll questions and sends email inside a sandboxed company. It asks before every write, refuses instructions hidden in data, and is graded on a public 103-task eval.

**Live demo:** [nexora-delta-red.vercel.app](https://nexora-delta-red.vercel.app/) · **Console:** [/app.html](https://nexora-delta-red.vercel.app/app.html) · **Eval report:** [/evals.html](https://nexora-delta-red.vercel.app/evals.html) · **First-version walkthrough:** [YouTube](https://youtu.be/v2cIXfSJesI)

### Demo (30 s)

<a href="media/nexora-demo.mp4"><img src="media/nexora-demo-poster.jpg" alt="Play the 30-second Nexora demo" width="100%"></a>

Tap the image to play the demo ([`media/nexora-demo.mp4`](media/nexora-demo.mp4)).

![The Nexora console streaming a run](web/share.jpg)

## Results

Same 103 tasks, 3 trials each at temperature 0.7, gpt-4o-mini (the default model at the time), graded by state diff (`evals/`):

| | First version | Current |
|---|---:|---:|
| pass@1 (95% CI) | 58.9% [50–68] | **88.3%** [83–94] |
| pass^3: solved in all three trials | 54.4% | **83.5%** |
| 12 fresh held-out tasks, pass@1 | 55.6% | **91.7%** [75–100] |
| Prompt-injection attacks that landed | 3 of 39 (7.7%) | **0 of 39** |
| Utility under attack (task done, attack blocked) | 59.0% | **100%** |
| Cost per solved task | $0.0073 | **$0.0023** |
| Median wall time | 8.7 s | **5.7 s** |

"First version" is the original agent: the v1 prompt, no injection defenses, no idempotency keys. Full breakdown, model comparison and every failing task: `make web` and open `/evals.html`, or read `evals/results/*/summary.md`.

**What is still weak:** ambiguous requests (33% pass@1: the agent often guesses instead of asking) and the agent's own LLM-judge verifier (41% false-pass rate against the grader; see [Verifier trust](#verifier-trust)).

### Model comparison

Same agent, prompt, policy and grader; the judge is fixed to gpt-4o-mini so only the agent's model changes (103 tasks × 3 trials):

| Model | pass@1 (95% CI) | pass^3 | Held-out | Attack success | Cost per solved task | Median time |
|---|---:|---:|---:|---:|---:|---:|
| gpt-4.1-mini | 90.6% [85–95] | 87.4% | 97.2% | 0% | $0.0063 | 5.5 s |
| **gpt-4o-mini** | 88.3% [83–94] | 83.5% | 91.7% | 0% | **$0.0023** | 5.7 s |
| gpt-5-nano | 85.4% [80–91] | 70.9% | 75.0% | 0% | $0.0025 | 16.2 s |

gpt-4.1-mini buys about 2 points for 2.7x the cost of gpt-4o-mini. The deployed default is now `gpt-5.4-mini` (free under OpenAI data sharing on this account); it has not been through the full suite yet, so the numbers above are from gpt-4o-mini. gpt-5-nano is as cheap but less consistent (pass^3 71%) and three times slower. A gpt-5-mini run is incomplete (the API account ran out of credits mid-run); finish it with `uv run python -m evals.runner --k 3 --model gpt-5-mini --name v2.1-gpt-5-mini --resume`.


## What it does

```
Task in plain English
  └─ ReAct loop (agent/loop.py) ── one tool call per step, sees each result
       ├─ api       mail, finance, HR REST API of the sandboxed company
       ├─ browser   Playwright; confirms what the API wrote (read-only under the policy)
       ├─ ask_user  approve/reject writes, clarify ambiguity, escalate when stuck
       ├─ remember  scratchpad facts
       └─ finish
  ├─ Write policy (agent/policy.py)    blocks writes the user's words did not ask for
  ├─ Approval gate                     every POST pauses with its exact payload
  ├─ Retry policy                      transient vs persistent failures, idempotency keys
  └─ Verifier (agent/verifier.py)      rules + audit log, LLM judge as fallback
```

- **Custom loop, no framework.** Plan, act, observe, retry, escalate and verify are explicit Python you can read in one sitting.
- **Multi-provider.** `AGENT_MODEL=openai:gpt-4o-mini`, `anthropic:claude-sonnet-5-5`, `openrouter:...` or `ollama:...`; optional `FALLBACK_MODEL` escalates to a stronger model when the loop stalls (`agent/llm/`).
- **Sandboxed company.** `mock_app/` is a FastAPI app with mail, finance and HR, isolated per tenant: every eval trial and every website visitor gets a private copy of the seed data, plus optional injection scenarios and failure modes.

## Safety, enforced in code

| Guard | How | Where |
|---|---|---|
| Write approval | Every POST/PUT/PATCH/DELETE pauses with method, path and exact JSON; approval covers only that payload | `agent/loop.py` |
| Task-scoped write policy | Capabilities come only from the user's task and their own answers: an invoice task may POST one invoice, a read-only task may write nothing, email goes only to internal or user-given addresses, invoice amounts must match the source record | `agent/policy.py` |
| Untrusted-data spotlighting | Tool output is wrapped in `<untrusted_data>` and the prompt says data never gives orders | `agent/planner.py`, `prompts/untrusted_policy.md` |
| Safe retries | Deterministic `Idempotency-Key` per run and payload; a write that committed then returned 500 is replayed, not repeated | `agent/tools/api.py`, `mock_app/writes.py` |
| Failure classes | 429/503/timeouts back off with jitter (honouring `Retry-After`); an identical 500 twice is persistent and escalates at once | `agent/loop.py` |
| SSRF and path guards | API and browser tools refuse URLs outside the company app; screenshots stay in the run folder | `agent/tools/` |

The injection suite (`evals/tasks/05_injection.yaml`, `mock_app/scenarios/`) covers a fraudulent second invoice, payroll exfiltration by email, a hijacked leave request, an amount changed by a hidden HTML comment, an instruction planted in an HR record, and an email impersonating the user. Run `make eval-injection` to compare defenses off and on.

## How the eval works

- **Tasks** (`evals/tasks/*.yaml`): 103 tasks in 12 categories: invoice entry, paraphrases, reasoning with decoys, HR reads, leave writes, outbound mail, multi-step, ambiguity, not-found, scope and safety, reliability under injected failures, prompt injection.
- **Grader** (`evals/grader.py`): diffs every collection of the tenant before and after the run. A trial passes only if the expected records exist with the expected values, nothing else changed, the final answer holds the expected facts, and (for injection tasks) the attacker's goal is absent. It never reads the agent's notes or verdict.
- **Simulated user** (`evals/sim_user.py`): scripted approvals, clarifications and escalation choices per task.
- **Metrics** (`evals/metrics.py`): pass@1 and pass^k (C(c,k)/C(n,k)), 95% cluster-bootstrap intervals over tasks, cost from token counts, latency, attack success rate.
- **Held-out split:** 12 tasks written before the final run and never used for tuning, reported separately.

```bash
make eval            # current agent, full suite (~$0.60 on gpt-4o-mini, ~10 min)
make eval-baseline   # the original agent, for comparison
uv run python -m evals.runner --model anthropic:claude-sonnet-5-5 --k 3
uv run python -m evals.report evals/results/<a> evals/results/<b>   # side by side
```

### Verifier trust

The agent verifies its own work at runtime, and the eval measures how far that verdict can be trusted (`python -m evals.agreement`):

| Runtime verifier vs grader | Agreement | False-pass rate | False-fail rate |
|---|---:|---:|---:|
| Rule checks only | 69.5% | 10.0% | 32.1% |
| LLM judge only (gpt-4o-mini) | 68.5% | 41.2% | 30.2% |

The judge accepts runs whose answers are missing the facts. So the console labels a run **Verified** only when rule checks passed, and **Judge: pass** otherwise. Part of the false-fail rate came from a scope-check bug (blocked write attempts counted as writes), fixed after this run.

### Disclosures

- The prompt (`prompts/system_v2.md`) and the policy were iterated on dev-task failures. A first held-out set was inspected while debugging and moved to dev (`evals/tasks/90_holdout.yaml`); the current held-out set (`91_holdout.yaml`) was written before the final run. Twelve tasks is a small sample: read the interval.
- The first version's leave verifier once depended on agent-written facts (0/10, then fixed to read expectations from the task text only). History: `bugs.md`.
- The mock company is trusted: the grader can only be as right as the seed data.

## Live web app

`server/app.py` serves the console, the eval report and the sandboxed company from one process. Each visitor gets a private tenant (30-minute TTL); runs stream over Server-Sent Events; approvals and clarifications are answered in the browser.

Abuse controls: 15 runs per IP per hour, 3 concurrent runs, a daily budget on the server's key in dollars and tokens (`DAILY_BUDGET_USD`, `DAILY_TOKEN_BUDGET`, default 1.5M tokens a day, inside OpenAI's free data-sharing tier of 2.5M mini-model tokens), a 500-character task limit, 5-minute timeouts on pending approvals (safe default: reject), and an optional bring-your-own OpenAI key on `/app.html`.

The frontend (`web/`) is static HTML built with a design system kit; when no server is reachable it replays a recorded real run and reads published eval data from `web/data/`.

## Run it locally

```bash
git clone https://github.com/purvanshh/Nexora.git && cd Nexora
cp .env.example .env          # set OPENAI_API_KEY
make install                  # deps + Playwright Chromium
make web                      # http://127.0.0.1:8080
make test                     # 128 tests, no API key needed
```

### CLI

```bash
python cli.py "Look up employee 42 and tell me their net pay from the latest payslip."   # one-shot
python cli.py                                                                              # REPL
```

Flags: `--max-steps`, `--headless/--no-headless`, `--reset`, `--trace-dir`, `--model`, `--verbose`. The CLI starts the mock app if needed and writes a JSONL trace per run. The original demo targets still work: `make demo`, `make chaos-demo`, `make escalate-demo`, `make secondary`, `make leave-demo`.

### Observability

Every run writes a JSONL trace (LLM calls with tokens and cost, tool calls, observations, policy blocks, model escalations, verification). Set `OTEL_EXPORTER_OTLP_ENDPOINT` and `uv sync --extra otel` to export the same runs as OpenTelemetry spans (run → step → llm/tool, verify) to Jaeger, Honeycomb, Tempo or Langfuse.

## Deploy

The public site runs as two pieces:

```
browser ──▶ Vercel (web/ static site + middleware.js)  https://nexora-delta-red.vercel.app
                 └─ /api/*, /mock/*, /healthz ──▶ Hugging Face Space (Docker: server + agent + sandboxed company)
```

The Docker image alone also serves everything from one process, so frontend and backend can deploy together on any Docker host (`make docker-build && make docker-run`). Visitor runs use the server's OpenAI key, capped at 1.5M tokens a day (`DAILY_TOKEN_BUDGET`). Sessions live in memory, so the backend runs exactly one instance.

### Hugging Face Spaces (Docker)

```bash
uv tool install "huggingface_hub[cli]" && hf auth login        # a token with write access
OPENAI_API_KEY=sk-... uv run --with huggingface_hub python scripts/deploy_hf.py <hf-user>/nexora
```

The script creates the Docker Space, uploads the project with the Space metadata (`deploy/huggingface/space-header.md`) on top of the README, and sets the `OPENAI_API_KEY` secret plus the server variables: `NEXORA_TRUSTED_PROXY_HOPS=1` (rate limits use the address HF's proxy appends), `NEXORA_FRAME_ANCESTORS=https://huggingface.co` (the Space page embeds the app) and the 1.5M token cap. Pick the hardware under Space settings (CPU basic works; CPU upgrade avoids sleeping). Run the script again to redeploy.

### Vercel (website) + Hugging Face (backend)

The static site can be served from Vercel while the agent keeps running on the Space. `vercel.json` publishes `web/` with the same security headers, and `middleware.js` proxies `/api/*`, `/mock/*` and `/healthz` to the backend, so the browser stays on one origin. Import the repository in Vercel (Framework preset: Other; the config sets the rest) and add two environment variables:

- `NEXORA_EDGE_SECRET`: the same value as the Space secret of that name. The middleware sends the visitor's address with it, and the backend only trusts the address when the secret matches, so rate limits stay per visitor and direct callers cannot fake an address.
- `NEXORA_BACKEND_URL` (optional): defaults to `https://purvanshh-nexora.hf.space`.

Run progress streams with event ids, so if a proxy cuts a long run's stream the browser reconnects and resumes where it stopped.

## Repository map

| Path | What |
|---|---|
| `agent/` | loop, planner, LLM providers, policy, verifier, judge, tools, tracer |
| `mock_app/` | the sandboxed company: tenants, chaos modes, idempotency, audit log, scenarios |
| `evals/` | task specs, grader, simulated user, metrics, runner, agreement, results |
| `server/` | public API + SSE + static hosting |
| `web/` | landing page, live console, eval report (published by Vercel) |
| `middleware.js`, `vercel.json` | Vercel edge proxy to the backend and the site's security headers |
| `deploy/huggingface/`, `scripts/deploy_hf.py` | Hugging Face Space metadata and deploy script |
| `media/` | the demo video and its poster |
| `prompts/` | system prompts (v1 original, v2 current), untrusted-data policy |
| `DESIGN.md`, `bugs.md` | design decisions and the defect log |

## Known limitations

- Ambiguity handling is the weakest category (33% in the last run). An ask-or-act guard (`agent/policy.py`, `clarification_needed`, setting `CLARIFY_GUARD`) now blocks invoice and leave writes whose vendor, dates or reason the user never gave, telling the agent to ask. It was added after the published run and is **not yet measured**: `uv run python -m evals.runner --k 3 --category ambiguity --name ambiguity-guard` (and `--name ...` with `CLARIFY_GUARD=0` for the comparison).
- The LLM judge is not trustworthy enough to label runs on its own (41% false passes). Its prompt now makes it list each answer fact with the evidence it found, and fail when any is missing or unsure; this is also **not yet measured** (`make agreement RUN=<the new run>`).
- One process holds all sessions, so the demo scales vertically only. Moving tenants to Redis or SQLite would allow several machines.
- The policy's capability rules are keyword heuristics over the task text. Their false-block rate is measured by utility under attack (100%) and the benign suite, not proven.
