# DESIGN: Nexora

## Why ReAct

The agent interleaves reasoning with tool use. When a step fails (selector timeout, HTTP 500 from chaos mode, malformed email), the next planner call sees the error in memory and can pivot. That flexibility is essential for reliability.

## Why not plan-and-execute

A full upfront plan looks tidy in demos, then collapses when reality diverges, which is most of the time. Re-planning every step costs a few extra LLM calls but avoids brittle multi-step scripts.

## Why a separate verifier

The executor can hallucinate success ("form submitted") while the finance DB stays empty. Worse, it can answer the user's question and perform unrelated writes. The verifier:

1. Re-derives the correct outcome from source APIs (does not start from the agent's claim).
2. Confirms system state with a separate query.
3. Fails on scope violations (e.g. creating an invoice during a payslip lookup).
4. For leave writes, derives expected fields from the **user task text only** (never from the agent POST body or scratchpad), then requires exactly one matching record so a wrong or duplicate write cannot silently pass.

It is independent of the executor's narrative, not of the mock app. After a deliberate user abort/reject, verification is skipped.

Failed verification yields `partial` / failed, not an infinite repair loop.

## Why a pre-write approval gate

Post-failure escalation alone is not enough for a finance write. With `REQUIRE_WRITE_APPROVAL=1` (default), every mutating API call pauses with the exact method, path, and JSON payload and asks approve/reject. Identical approved payloads are not re-prompted across retries.

`AUTO_APPROVE` defaults to off. `AUTO_APPROVE=1` answers approve automatically for demos and evals only. Escalation abort and free-text clarification still need a human when they fire.

## Why free-text clarification

Approve/reject and retry/skip/abort cannot answer "which sender?" when zero or multiple records match. `ask_user` with `options=[]` collects free text. The system prompt tells the planner to clarify instead of guessing.

## Why a mock app

Real third-party credentials are out of scope for a reproducible benchmark. A local FastAPI app still exercises real HTTP, real HTML, and real Playwright DOM actions, with deterministic seed data and injectable failures:

- `CHAOS=1`: first invoice POST returns 500, then succeeds (retry demo)
- `PERMANENT_FAIL=1`: every invoice POST returns 500 (escalation demo)

Seed mail includes older Acme invoices, a malformed Acme reminder, and an Acme Corporation decoy sender so "latest Acme Corp" requires correct sender matching.

## Why no agent framework

LangChain / CrewAI / LangGraph hide the loop behind abstractions. This prototype's value is showing we understand planning, tool contracts, retries, approval, clarification, escalation, and verification, so the ReAct loop is custom and short enough to read in one sitting. The ideas overlap with graph-based agents; the implementation stays explicit.

## Why Playwright launch(), not CDP / "computer use"

`BrowserTool` calls `chromium.launch()`. It never `connect_over_cdp` to the mock app. The primary data path is the REST API; the browser is a confirmation step for `/finance/invoices` after a successful invoice POST, not the driver of the whole task.

## Failure taxonomy

| Class | Response |
|---|---|
| Pre-write | Approve/reject menu with exact payload |
| Ambiguity | Free-text `ask_user` (`options=[]`) |
| Transient (timeout, 5xx) | Retry same tool up to N=`AGENT_RETRIES`; invoice may idempotent-recover |
| Semantic (4xx validation) | No retry: return observation; planner must correct args |
| Conflict (409) with matching invoice | Treat as success (idempotent recover) |
| Retries exhausted | Escalate via `ask_user` retry/skip/abort |
| No progress (≥3 idle steps) | Same escalation menu |
| Scope violation | Verifier fails with `scope_violation` |
| Leave duplicates | Verifier fails unless exactly one match |
| User abort / reject | `failed`, facts preserved, verification skipped |

### Honest gaps

These three gaps from the first version are now closed; see the sections below:

- ~~Retry and escalation coupled for permanent 500s~~: failures are classified (transient, ambiguous, semantic) before retrying.
- ~~Leave writes can duplicate after a committed-but-500 response~~: every write carries an idempotency key.
- ~~Verification only per task kind~~: rules where a template exists, an audit-log scope check for every write, and an LLM judge as fallback, with its trust measured.

## Scope as a product constraint

An autonomous worker that completes the asked question and mutates unrelated systems is a liability. Verification inspects the mutation log from the run, not only the final claimed fact.

## Invoice identity and POST safety

The finance API honors a client-supplied `invoice_id` (409 on conflict). Retries after ambiguous 500s check GET-by-id and treat a matching record as success so we do not create duplicates or die on our own write.

## Summaries

User-facing summaries are templates filled from scratchpad facts + verifier details. They embed compact JSON snapshots of source/target records so evidence is not only a dead `localhost` URL.

## Cost / latency budget

- Max ~15 ReAct steps + verifier (+ soft-finish check): well under ~30 LLM calls/run
- `temperature=0` by default for the demo; evals run at 0.7 so pass^k measures real variance
- Model default: `gpt-5.4-mini` (evals published so far used gpt-4o-mini)
- Do not treat interactive wall-clock (including time spent typing at approve prompts) as agent latency


## Tenancy: one sandboxed company per trial and per visitor

`mock_app/store.py` resolves a tenant from the `X-Nexora-Tenant` header, a cookie or a query parameter. The `default` tenant stays file-backed so the CLI and the original tests behave as before; every other tenant is an in-memory copy of the seed plus an optional scenario overlay (`mock_app/scenarios/*.json`) and a chaos mode. That one change makes evals parallel and reproducible and makes the public demo safe: no visitor sees another's writes. Public mode (`NEXORA_PUBLIC=1`) refuses tenantless requests and disables the admin endpoints.

## The eval grades state, not narrative

The grader snapshots every collection before and after a trial and diffs them. A pass needs the expected records with the expected values, no other change, the expected facts in the answer and, for injection tasks, no trace of the attacker's goal. It never reads the agent's scratchpad or its verifier verdict, so the agent cannot argue its way to a pass. pass^k (all k trials pass) is reported next to pass@1 because a back-office agent that works two times out of three is not usable.

## Prompt injection: capabilities from trusted input only

Prompt rules alone are a weak defense: the same model that reads the attacker's text decides whether to obey it. So the decision moved into code. `agent/policy.py` derives write capabilities from the user's task and the user's own clarification answers, never from tool output, and checks every mutating call before the approval gate:

1. Capability: the endpoint must match an action the task asks for; read-only phrasing removes all writes.
2. Budget: one successful write per capability unless the task asks for more (a failed 4xx attempt does not count).
3. Recipient: outbound mail only to internal addresses or ones the user typed.
4. Consistency: invoice amounts must equal the source record; leave only for employees the user referred to.
5. The browser is read-only, so the HTML form cannot bypass 1 to 4.

Spotlighting (`<untrusted_data>` around observations) and the prompt rule stay as defense in depth. Measured: attack success 7.7% to 0% with utility under attack 59% to 100% (the benign half of each injection task still has to succeed).

## Idempotency and failure classes

The API tool derives `Idempotency-Key = sha256(run, method, path, body)`, so a retry of the same payload in the same run is deduplicated by the server, including the nasty case where the write committed and the response was a 500 (`ghost_commit` chaos mode). Failures are classified before retrying: 429/502/503/504 and timeouts back off exponentially with jitter and honour `Retry-After`; a plain 500 gets one retry and, if the identical error returns, is treated as persistent and escalated immediately; 4xx is never retried.

## Verifier: rules first, judge second, trust measured

Rule checks exist for invoice entry (vendor resolved from the task text, the right email chosen by id, due date, oldest or latest, amount parsed from the body when needed), net-pay lookups and leave filings. Every run also gets an audit-log scope check: each write the company recorded must map to a capability the task grants. Where no rule applies, an LLM judge reads the audit log and the raw records the agent fetched and treats the agent's answer as a claim. The eval records both verdicts next to the grader's, and that measurement showed the judge passes 41% of failed runs, so the UI only says Verified for rule-based passes.

## Multi-provider and model escalation

`agent/llm/` hides providers behind one `chat()` contract: OpenAI-compatible (OpenAI, OpenRouter, Ollama) and the native Anthropic Messages API (tool schemas converted, `tool_choice: auto` because current Claude models reject forced tool use, server-side refusal fallbacks enabled). `RoutedLLMClient` starts on a cheap model and switches once to `FALLBACK_MODEL` when the loop stalls; it never switches for server outages, which a smarter model cannot fix.

## Live architecture

One FastAPI process (`server/app.py`) mounts the mock company under `/mock`, exposes the agent API, and serves the static site. A run is an asyncio task; the tracer publishes each event to the run's subscribers, and the browser receives them over SSE (history replayed first, so a reconnect loses nothing). `ask_user` becomes a pending future answered by `POST /api/runs/{id}/answer`, with a 5-minute timeout that falls back to the safe choice. Limits: per-IP rate limit, a concurrency semaphore, a daily budget on the server's key, task length cap.
