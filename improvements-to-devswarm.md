# Improvements to DevSwarm / gitagent

## Critical Gap: `run_swarm` has no model selection

### The problem

`run_swarm` spawns Codex subagents with no way to specify a different model.
If you want a swarm of Claude Sonnet or Opus agents — which are significantly
more capable for reasoning-heavy tasks — there's no path.

Current tool signatures:

| Tool | Model control |
|---|---|
| `run_swarm` | ❌ None — Codex only |
| `run_agent` | ✅ `model` param (any alias/ID) |
| `run_task` | ⚠️ `mode` param (maps to preset model tier, not specific model) |

### What's missing

```json
// What you'd want:
{
  "tool": "run_swarm",
  "prompt": "...",
  "model": "claude-sonnet-4-6",   // ← doesn't exist
  "max_agents": 5
}
```

### Why it matters

- Codex and Claude have very different strengths. Codex is fast and good at
  code edits. Claude Sonnet/Opus is better at reasoning, synthesis, and
  multi-step analysis — exactly what a "thinking swarm" needs.
- There's no way to compose a swarm of reasoners without manually firing
  multiple `run_agent` calls and stitching results yourself.
- `run_task` presets help but they're fixed chains (explore → report),
  not true parallel swarms.

### Proposed fix

Add a `model` param to `run_swarm`:

```json
{
  "prompt": "Analyse our compression benchmarks and propose improvements",
  "model": "claude-sonnet-4-6",
  "max_agents": 4,
  "writable": false
}
```

Or add a `run_claude_swarm` variant that defaults to Claude and accepts
a `mode` (smart/deep/rush) to control cost vs quality.

## Second Gap: `run_agent` calls don't actually run in parallel

Even when multiple `run_agent` tool calls are sent in a single message block
(the correct way to parallelize in Claude Code), the gitagent MCP executes
them **sequentially**, not concurrently.

Visible in the UI — each agent shows `Running…` one after another, not
simultaneously. A true swarm would launch all agents at the same time.

### Why it matters

- A 4-agent swarm that should take ~60s takes ~240s instead
- Defeats the purpose of parallel exploration
- `run_swarm` exists specifically to solve this, but is Codex-only (Gap 1)
- So there is currently **no way** to run a parallel swarm of Claude agents

### Proposed fix

`run_agent` should detect batched tool calls and launch goroutines for each,
or expose a `parallel: true` flag explicitly.

---

## Workaround today

Fire multiple `run_agent` calls in parallel manually, each with a different
role and `model: "claude-sonnet-4-6"`:

```
run_agent(role=explorer,    model=sonnet, prompt="dig into the codebase")
run_agent(role=reviewer,    model=sonnet, prompt="critique the approach")
run_agent(role=architect,   model=sonnet, prompt="design improvements")
run_agent(role=synthesizer, model=sonnet, prompt="combine into action plan")
```

This works but requires manual orchestration and the agents don't share
context between each other the way a proper swarm would — and as noted above,
they still run sequentially despite being sent in one message.
