# Where ARI's brain runs

ARI's brain has three places to run, tried in order on every message:

1. **Claude on Alec's plan** (default, `ARI_BRAIN_PROVIDER=plan`). `ari_core/brain_plan.py`
   runs the brain through the Claude Agent SDK under the plan login, so texting ARI
   spends no API key. It is the same brain: the same system prompt, and ARI's tools offered
   as an in-process MCP server whose handlers call the same `dispatch_tool`, so approvals
   and the execution gateway are unchanged. Claude Code's own tools are off except
   WebSearch, none of Alec's Claude Code settings or hooks load, and the API key is
   stripped from the session's environment (`builder.claude_env`).
2. **ARI's local model** (`ari_core/local_model.py`), when the plan can't answer. A small
   open-weight model on the Mac answers simple texts from the conversation only, with no
   tools, and every such reply ends with a note that it was answered offline.
3. **A plain text** saying which of the two failed, when both are down. Failures reach
   Alec by text, never only a log.

`ARI_BRAIN_PROVIDER=api` puts the brain back on the Anthropic API (`brain._respond_via_api`,
Haiku first, Sonnet for depth). The brain eval (`evals/brain/run_eval.py`) still measures
that path.

Model choice on the plan: `ARI_PLAN_MODEL` (default `sonnet`). A message that starts with
"think:" or "research:", or is long, runs at high effort; everything else at medium.

## What runs where today

| Piece | Runs on |
|---|---|
| Texting ARI (the brain) | Plan, then local model |
| ARI's own record (`self_record.py`) | Local model, else plain facts |
| Builds (`builder.py`) | Plan (Claude Code), already |
| Morning and night review, build story, script review | Plan (`brain_plan.complete`, structured output) |
| Company research for job applications | Plan, with WebSearch only |

`brain_plan.complete(system, prompt, *, schema=None, model=None, effort="medium",
web_search=False)` is the one-shot entry point for any job that needs one answer and no ARI
tools: it returns text, or a dict matching `schema`, and raises `PlanUnavailable`. Jobs on
the plan record no API spend. With `ARI_BRAIN_PROVIDER=api`, every piece goes back to the
API exactly as before.

## ARI's own record

Each night after 10:30 PM the iMessage poll writes one entry (`keep_daily_record`; it
sends Alec nothing, and a failure reaches him through the watchdog).
`python -m ari_core.self_record write` adds one by hand. An entry holds what shipped, which tools
were used, and where the brain ran (on the plan, offline, or not at all, from
`~/ARI/logs/ari-events.jsonl`). The local model writes it in ARI's voice from those facts
only; if the local model is off, the plain facts are kept instead. Entries are ARI notes
titled "ARI's record: <date>", raw material for the self-documentation machine. The polished
Day N story still comes from the main brain and Alec's approval.

## Setting up the local model

ARI's local model is **Qwen 3.5 4B, from Qwen's own repository (`Qwen/Qwen3.5-4B`)**,
Apache 2.0, run with Apple's mlx-lm (MIT). Alec chose it on Dec 10, 2026. The Mac is an M1
with 8 GB, which holds a 4B model at 4-bit. mlx-lm was chosen over Ollama and llama.cpp,
which both had serious security bugs in 2026 (Ollama CVE-2026-7482; several llama-server
CVEs still unpatched in June).

**No abliterated, uncensored or other community-modified weights in ARI.** They come from
individual uploaders rather than the original publisher, usually reason worse, and remove
the refusals that help stop an instruction hidden in an email or web page from becoming an
action. ARI runs unattended with Alec's messages, calendar and Mac control, so that matters.
Anything else to try out runs as a separate chat on the Mac, with no tools and no access
to ARI.

Alec runs these himself; ARI installs nothing. The 4-bit copy is made on the Mac from the
official safetensors, so no third-party quantization is downloaded:

```
uv tool install mlx-lm==<pinned version>
mlx_lm.convert --hf-path Qwen/Qwen3.5-4B -q --mlx-path ~/ARI/models/qwen3.5-4b-4bit
mlx_lm.server --model ~/ARI/models/qwen3.5-4b-4bit --host 127.0.0.1 --port 8080
```

Rules: bind to 127.0.0.1 only (ARI refuses any non-loopback URL), pin the mlx-lm version,
and take weights only from `Qwen/Qwen3.5-4B` in safetensors form.

Settings: `ARI_LOCAL_MODEL_URL` (default `http://127.0.0.1:8080/v1`), `ARI_LOCAL_MODEL`
(the model name the server expects; `off` turns the local model off).

## Not verified

- A live plan session from ARI on the Mac, and how much of the plan's usage limit texting uses.
- The local model on the Mac: its speed, whether converting to 4-bit fits in 8 GB, and
  whether `default_model` is the name the installed mlx-lm server accepts.
- Tool use history: on the plan, ARI keeps the words of each turn, not its tool calls.
