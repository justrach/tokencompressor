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

---

## Third Gap: No orchestrator-level task/file partitioning

### The problem

Both gaps above share a root cause: devswarm has **no planner step** that assigns
agents disjoint units of work before they start running.

Every framework in the ecosystem has converged on one of two solutions:

| Approach | Who uses it | How it works |
|---|---|---|
| **Git worktrees** | OpenAI Codex | Each agent gets a full isolated repo copy. P(collision) = 0. Conflicts surface at PR merge. |
| **Planner-first manifest** | JeffSkynird pattern, Codex CSV workers | Orchestrator emits a JSONL/CSV task list with explicit `context_files` allowlists and per-agent `write_root`s. Workers run in sandbox copies. |
| **Prompt-scoped areas** | opencode (anomalyco) | System prompt says "focus on this area." No formal mechanism — relies on agent discipline. |
| **Sequential execution** | CrewAI `Process.sequential`, AutoGen | Sidestep concurrency entirely. No parallelism. |

### The mathematics

The birthday paradox tells us exactly when partitioning matters.
For N agents choosing from F files uniformly at random:

```
P(≥1 collision) = 1 - prod_{k=0}^{N-1}(1 - k/F)

N=4,  F=100  →  5.9%   — manageable
N=8,  F=20   →  93.3%  — virtually certain collision
N=16, F=100  →  69.4%  — high risk
```

**The key insight**: if tasks don't map to many distinct files (low F relative to N),
you're almost guaranteed collisions regardless of locking strategy. Locking prevents
data loss but can't prevent wasted work — an agent rewrites a file that another agent
just changed, and both edits were valid, but one gets discarded after the lock releases.

Partitioning makes P(collision) = 0 **by construction**, with zero lock overhead.
You pay in **planning latency** and **tail latency from partition imbalance** instead.

### When partitioning wins vs flock

```
Partitioned wins when:
  - Task decomposition is known before agents start (planner-first)
  - N > sqrt(F) — birthday risk is non-trivial
  - Files map cleanly to tasks (no shared config / header files)

Partitioned loses when:
  - Files are interdependent (shared types.ts, constants, config)
  - Tasks discover new files mid-run (agents can't respect pre-assigned allowlists)
  - Partition is highly skewed → one slow agent stalls the merge step
```

The `concurrency_sim.py` models this with strategy `"partitioned"` — including a
`partition_balance` param to simulate hot-shard skew. See `print_partition_scaling()`
and `print_partition_imbalance()` for the numbers.

### What Codex actually does

OpenAI Codex uses **git worktrees**: one isolated copy of the repo per agent.
This is the ultimate partition — each agent owns its entire world.
Conflicts surface at merge time as explicit diffs you can review and accept/reject.

**Critical real-world failure mode** (observed in community):
If agent A merges first and the base branch changes, agent B's stale snapshot
fails to rebase. This is the worktree equivalent of the ABA problem.
Workaround: all parallel tasks target a shared **integration branch**, not `main` directly.

### Proposed fix for devswarm

Add a `plan` phase that emits a task manifest before agents launch:

```json
{
  "tasks": [
    {
      "id": "t1", "agent": 0, "role": "explorer",
      "write_root": "src/auth/",
      "context_files": ["src/auth/index.ts", "src/auth/tokens.ts"],
      "deps": []
    },
    {
      "id": "t2", "agent": 1, "role": "implementer",
      "write_root": "src/api/",
      "context_files": ["src/api/routes.ts"],
      "deps": ["t1"]
    }
  ]
}
```

Each agent is sandboxed to its `write_root`. The harness enforces the allowlist
(reject writes outside `write_root`). For shared files (like `package.json`),
fall back to `flock` within the harness.

### The hybrid answer

For devswarm's use case, the optimal strategy is **layered**:

```
Layer 1 — Planner (LLM call):
  Given the task, emit a JSONL manifest partitioning files across agents.
  Cost: ~1-2s planning latency.

Layer 2 — Harness enforces allowlists:
  Each agent's write tool is sandboxed to its assigned file set.
  No cross-agent writes possible → P(collision) = 0.

Layer 3 — flock as fallback for shared files:
  Config files, lockfiles, generated manifests that no partition can exclude.
  flock(LOCK_EX) with rho ≈ 0.003 → <2% overhead even at N=32.

Layer 4 — Integration branch pattern:
  All agents target a shared integration branch (not main).
  Merge integration → main after human review.
  Prevents stale-snapshot failure when one agent finishes first.
```
