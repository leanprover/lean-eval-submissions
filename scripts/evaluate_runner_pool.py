#!/usr/bin/env python3
"""Map the `EVALUATE_RUNNER_POOL` repository variable to evaluation runners.

This table is the single source of the `runs-on` and admission expressions in
`.github/workflows/evaluate-attempt.yml`; tests assert that the workflow
contains exactly the expressions rendered here, and the runner-pool watchdog
uses the same table to decide whether a held attempt can run now.

Values:

- `baif`: both tiers on the BAIF self-hosted slots.
- `baif-degraded`: set by the watchdog when BAIF stops taking jobs. Standard
  attempts use GitHub-hosted runners; large attempts are held for an operator.
- `github`: the same routing as `baif-degraded`, but set by a human, so the
  watchdog never changes it.
- `namespace`: the shared leanprover Namespace workspace (explicit opt-in).
- `off`, unset or anything else: every attempt is held. Nothing is evaluated,
  nothing is recorded in State, and the watchdog reports the held runs.
"""
from __future__ import annotations

import argparse
import json

VARIABLE = "EVALUATE_RUNNER_POOL"
TIERS = ("standard", "large")
NAMESPACE_FEATURE = "namespace-features:container.privileged=true"
GITHUB_HOSTED = ["ubuntu-24.04"]
# A syntactically valid label for the skipped `evaluate` job of a held attempt.
HELD = ["ubuntu-26.04"]
POOLS: dict[str, dict[str, list[str]]] = {
    "baif": {
        "standard": ["self-hosted", "lean-eval-baif-standard"],
        "large": ["self-hosted", "lean-eval-baif-large"],
    },
    "baif-degraded": {"standard": GITHUB_HOSTED},
    "github": {"standard": GITHUB_HOSTED},
    "namespace": {
        "standard": ["nscloud-ubuntu-24.04-amd64-16x32-with-features", NAMESPACE_FEATURE],
        "large": ["nscloud-ubuntu-24.04-amd64-32x64-with-features", NAMESPACE_FEATURE],
    },
}
BAIF_LABELS = {POOLS["baif"][tier][-1]: tier for tier in TIERS}


def labels(pool: str, tier: str) -> list[str] | None:
    """Runner labels for an attempt, or None when the attempt is held."""
    if tier not in TIERS:
        raise ValueError(f"unknown runner tier {tier!r}")
    return POOLS.get(pool.lower(), {}).get(tier)


def serves(pool: str, tier: str) -> bool:
    return labels(pool, tier) is not None


def _routes() -> list[tuple[str, str, list[str]]]:
    return [(pool, tier, runners) for pool, tiers in POOLS.items()
            for tier, runners in tiers.items()]


def _condition(pool: str, tier: str) -> str:
    return f"vars.{VARIABLE} == '{pool}' && inputs.runner_tier == '{tier}'"


def admission_expression() -> str:
    """True exactly when the current variable value serves the attempt's tier."""
    return " || ".join(f"({_condition(pool, tier)})" for pool, tier, _ in _routes())


def runs_on_expression() -> str:
    """The attempt's labels as JSON, with a valid placeholder when held."""
    branches = [f"{_condition(pool, tier)} && '{json.dumps(runners, separators=(',', ':'))}'"
                for pool, tier, runners in _routes()]
    held = json.dumps(HELD, separators=(",", ":"))
    return "fromJSON(" + " || ".join([*branches, f"'{held}'"]) + ")"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool", default="")
    parser.add_argument("--tier", choices=TIERS, required=True)
    args = parser.parse_args()
    print(json.dumps({"serves": serves(args.pool, args.tier),
                      "labels": labels(args.pool, args.tier)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
