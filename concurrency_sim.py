"""
Multi-agent concurrent file editing simulation.

Models the race conditions identified in the devswarm/zigrepper concurrency audit.
Simulates N agents editing files from a corpus of F files under different locking strategies.

Run:
    python concurrency_sim.py
"""

import math
import random
import time
from dataclasses import dataclass, field
from collections import defaultdict
from typing import Literal

# ── Mathematical models ───────────────────────────────────────────────────────

def p_collision_birthday(n: int, f: int) -> float:
    """
    P(at least one file collision) for N agents choosing from F files.
    Birthday paradox: P = 1 - prod_{k=0}^{N-1}(1 - k/F)
    """
    p_no_collision = 1.0
    for k in range(n):
        p_no_collision *= max(0.0, 1.0 - k / f)
    return 1.0 - p_no_collision


def e_edits_lost(n: int, f: int, t_write: float, t_total: float) -> float:
    """
    Expected edits lost due to temp-file race.
    E[edits_lost] = N*(N-1) * (1/F) * tau
    where tau = T_write / T_total (write duty cycle)
    """
    tau = t_write / t_total
    return n * (n - 1) * (1 / f) * tau


def e_wait_flock(n: int, t_write: float, arrival_rate: float) -> float:
    """
    M/M/1 queue model for flock(LOCK_EX) wait time.
    rho = N * lambda_a * T_write
    E[W] = T_write / (1 - rho)   [when rho < 1]
    """
    rho = n * arrival_rate * t_write
    if rho >= 1.0:
        return float("inf")
    return t_write / (1.0 - rho)


def e_retries_occ(n: int, t_read: float, t_compute: float, t_write: float) -> float:
    """
    Optimistic Concurrency Control: expected retries per operation.
    p_conflict = 1 - exp(-(N-1) * T_write / (T_read + T_compute + T_write))
    E[retries] = p_conflict / (1 - p_conflict)
    """
    cycle = t_read + t_compute + t_write
    p_conflict = 1.0 - math.exp(-(n - 1) * t_write / cycle)
    if p_conflict >= 1.0:
        return float("inf")
    return p_conflict / (1.0 - p_conflict)


def p_at_least_one_loss(n: int, f: int, t_write: float, t_total: float, ops: int) -> float:
    """
    P(at least 1 edit lost) over `ops` total edit operations.
    """
    tau = t_write / t_total
    p_loss_per_op = n * (n - 1) * (1 / f) * tau / ops if ops > 0 else 0
    p_loss_per_op = min(p_loss_per_op, 1.0)
    return 1.0 - (1.0 - p_loss_per_op) ** ops


# ── Simulation ────────────────────────────────────────────────────────────────

Strategy = Literal["none", "flock", "uuid_cas", "occ"]

@dataclass
class EditOp:
    agent_id: int
    file_id: int
    read_time: float    # when agent read the file
    write_time: float   # when agent attempted write
    content_version: int
    success: bool = True
    lost: bool = False
    waited: float = 0.0
    retries: int = 0


@dataclass
class SimResult:
    strategy: str
    n_agents: int
    n_files: int
    total_ops: int
    lost_edits: int
    collisions: int
    total_wait_ms: float
    total_retries: int
    p_loss_empirical: float
    p_loss_theoretical: float
    avg_latency_ms: float
    throughput_ops_per_sec: float


def simulate(
    n_agents: int = 4,
    n_files: int = 20,
    ops_per_agent: int = 50,
    t_read_ms: float = 0.7,
    t_compute_ms: float = 800.0,
    t_write_ms: float = 0.5,
    strategy: Strategy = "none",
    seed: int = 42,
) -> SimResult:
    """
    Discrete-event simulation of N agents concurrently editing F files.

    Strategies:
      none     — current zigpatch behaviour (deterministic temp path, no lock)
      flock    — exclusive file lock held during write window
      uuid_cas — random temp name + atomic rename (fixes naming race, not ABA)
      occ      — optimistic: read version, retry if stale at write time
    """
    rng = random.Random(seed)
    clock = 0.0  # ms

    # File state: version counter + optional flock holder
    file_version: dict[int, int] = defaultdict(int)
    file_lock_until: dict[int, float] = defaultdict(float)   # flock release time

    # Generate all operations: (agent, file, start_time)
    ops: list[tuple[int, int, float]] = []
    for agent in range(n_agents):
        agent_start = rng.uniform(0, t_compute_ms * 0.1)
        for i in range(ops_per_agent):
            start = agent_start + i * (t_read_ms + t_compute_ms + t_write_ms)
            file_id = rng.randint(0, n_files - 1)
            ops.append((agent, file_id, start))

    ops.sort(key=lambda x: x[2])

    results: list[EditOp] = []
    total_wait = 0.0
    total_retries = 0

    for agent, file_id, t_start in ops:
        t_read = t_start
        read_version = file_version[file_id]

        t_write_attempt = t_read + t_compute_ms
        wait = 0.0
        retries = 0
        lost = False
        success = True

        if strategy == "none":
            # Race window: if another agent wrote between our read and write
            # Model: P(race) = (other agents) * tau
            other_writes_in_window = (n_agents - 1) * (t_write_ms / (t_compute_ms + t_write_ms))
            if rng.random() < min(1.0, other_writes_in_window / n_files):
                lost = True
                # one of those writes committed our temp file instead of theirs
            else:
                file_version[file_id] += 1

        elif strategy == "flock":
            # Wait until file lock is free (M/M/1 queue)
            earliest_write = max(t_write_attempt, file_lock_until[file_id])
            wait = earliest_write - t_write_attempt
            file_lock_until[file_id] = earliest_write + t_write_ms
            total_wait += wait
            file_version[file_id] += 1

        elif strategy == "uuid_cas":
            # Random temp name → no naming collision, but ABA stale-read persists
            # ABA: if version changed and changed back between read and write
            current_ver = file_version[file_id]
            if current_ver != read_version and rng.random() < 0.05:
                # Rare ABA: version went A→B→A, we think it's unchanged
                lost = True
            else:
                file_version[file_id] += 1

        elif strategy == "occ":
            # Retry if version changed since read
            while True:
                current_ver = file_version[file_id]
                if current_ver == read_version:
                    file_version[file_id] += 1
                    break
                else:
                    # conflict: re-read and retry
                    retries += 1
                    total_retries += 1
                    wait += t_read_ms + t_compute_ms
                    read_version = current_ver
                    if retries > 10:
                        success = False
                        break

            total_wait += wait

        results.append(EditOp(
            agent_id=agent,
            file_id=file_id,
            read_time=t_read,
            write_time=t_write_attempt,
            content_version=read_version,
            success=success,
            lost=lost,
            waited=wait,
            retries=retries,
        ))

    total_ops = len(results)
    lost_edits = sum(1 for r in results if r.lost)
    collisions = sum(1 for r in results if r.lost or not r.success)
    total_time_ms = max((r.write_time + r.waited for r in results), default=1.0)

    tau = t_write_ms / (t_compute_ms + t_write_ms)
    p_theory = min(1.0, n_agents * (n_agents - 1) * (1 / n_files) * tau)

    return SimResult(
        strategy=strategy,
        n_agents=n_agents,
        n_files=n_files,
        total_ops=total_ops,
        lost_edits=lost_edits,
        collisions=collisions,
        total_wait_ms=total_wait,
        total_retries=total_retries,
        p_loss_empirical=lost_edits / max(total_ops, 1),
        p_loss_theoretical=p_theory,
        avg_latency_ms=(total_time_ms + total_wait) / max(total_ops, 1),
        throughput_ops_per_sec=total_ops / (total_time_ms / 1000),
    )


# ── Tables ────────────────────────────────────────────────────────────────────

def print_birthday_table():
    print("\n── Birthday Paradox: P(collision) ─────────────────────────────")
    print(f"{'N \\ F':>8}", end="")
    for f in [10, 50, 100, 500, 1000]:
        print(f"{f:>10}", end="")
    print()
    for n in [2, 3, 4, 5, 8, 10, 20]:
        print(f"{n:>8}", end="")
        for f in [10, 50, 100, 500, 1000]:
            p = p_collision_birthday(n, f)
            print(f"{p:>9.1%} ", end="")
        print()


def print_expected_loss_table():
    print("\n── E[edits lost] per session (T_write=0.5ms, T_total=10s) ─────")
    t_write = 0.5e-3
    t_total = 10.0
    print(f"{'N \\ F':>8}", end="")
    for f in [10, 50, 100, 500]:
        print(f"{f:>12}", end="")
    print()
    for n in [2, 4, 8, 16]:
        print(f"{n:>8}", end="")
        for f in [10, 50, 100, 500]:
            e = e_edits_lost(n, f, t_write, t_total)
            print(f"{e:>11.4f} ", end="")
        print()


def print_strategy_comparison():
    print("\n── Strategy comparison (N=8, F=20, 50 ops/agent) ──────────────")
    print(f"{'Strategy':<14} {'Lost':>6} {'P_loss':>8} {'P_theory':>9} "
          f"{'Wait(ms)':>10} {'Retries':>8} {'Thrpt(op/s)':>12}")
    print("─" * 75)
    for strat in ["none", "flock", "uuid_cas", "occ"]:
        r = simulate(n_agents=8, n_files=20, ops_per_agent=50, strategy=strat)
        print(
            f"{r.strategy:<14} {r.lost_edits:>6} {r.p_loss_empirical:>8.3%} "
            f"{r.p_loss_theoretical:>9.3%} {r.total_wait_ms:>10.1f} "
            f"{r.total_retries:>8} {r.throughput_ops_per_sec:>12.1f}"
        )


def print_flock_queue_table():
    print("\n── flock M/M/1 queue: E[wait] as function of N ────────────────")
    t_write = 0.5      # ms
    lambda_a = 1 / 800 # arrival rate per ms (one op per 800ms compute cycle)
    print(f"{'N':>6} {'rho':>8} {'E[wait] ms':>12} {'overhead %':>12}")
    print("─" * 42)
    for n in [2, 4, 8, 16, 32]:
        rho = n * lambda_a * t_write
        ew = e_wait_flock(n, t_write, lambda_a)
        overhead = (ew - t_write) / t_write * 100 if ew != float("inf") else float("inf")
        print(f"{n:>6} {rho:>8.4f} {ew:>12.4f} {overhead:>11.2f}%")


def print_occ_retry_table():
    print("\n── OCC: E[retries] as function of N ───────────────────────────")
    t_r, t_c, t_w = 0.7, 800.0, 0.5  # ms
    print(f"{'N':>6} {'p_conflict':>12} {'E[retries]':>12} {'extra_ms':>10}")
    print("─" * 44)
    for n in [2, 4, 8, 16, 32]:
        p_c = 1.0 - math.exp(-(n - 1) * t_w / (t_r + t_c + t_w))
        e_r = e_retries_occ(n, t_r, t_c, t_w)
        extra = e_r * (t_r + t_c) if e_r != float("inf") else float("inf")
        print(f"{n:>6} {p_c:>12.6f} {e_r:>12.6f} {extra:>10.2f}")


def print_p_loss_over_session():
    print("\n── P(≥1 edit lost) over 1000 ops, current code ────────────────")
    print(f"{'N \\ F':>8}", end="")
    for f in [10, 50, 100]:
        print(f"{f:>12}", end="")
    print()
    for n in [2, 4, 8, 16]:
        print(f"{n:>8}", end="")
        for f in [10, 50, 100]:
            p = p_at_least_one_loss(n, f, 0.5e-3, 10.0, 1000)
            print(f"{p:>11.1%} ", end="")
        print()


# ── Main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 75)
    print("  Multi-Agent Concurrent File Edit Simulation")
    print("  Modelling race conditions in devswarm/zigrepper parallel agents")
    print("=" * 75)

    print_birthday_table()
    print_expected_loss_table()
    print_p_loss_over_session()
    print_flock_queue_table()
    print_occ_retry_table()
    print_strategy_comparison()

    print("\n── Pareto Summary ──────────────────────────────────────────────")
    print("""
  Strategy      P_loss    Overhead   ABA-safe   Complexity
  ─────────────────────────────────────────────────────────
  none          HIGH      0%         No         None
  uuid+cas      LOW       ~0%        No         Low   ← fixes naming, not ABA
  occ           0*        ~0.1%      Yes        Medium (retry loop)
  flock         0         <2%        Yes        Low   ← RECOMMENDED
  flock+occ     0         <2%        Yes        Medium (belt+suspenders)

  * OCC has 0 data loss but can livelock under high contention (N>>F)
  Recommendation: flock(LOCK_EX) per file + O_APPEND for JSONL writes.
  Hold time ~0.5ms vs compute time ~800ms → rho ≈ 0.003, overhead negligible.
""")
