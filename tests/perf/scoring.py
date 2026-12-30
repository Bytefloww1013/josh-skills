#!/usr/bin/env python3
"""Deterministic scoring, CI order statistics, noise floor, and policy rules.

Implements:
- Sub-score: s(v) = 100 * clamp(ln(k/v) / ln(k/g), 0, 1)
  with frozen calibration anchors g = 0.5 * p50 and k = 4 * p95.
- 8 groups x 4 metrics = 32 categories; category score is worst benchmark in group.
- Error gate: wrong exit code or changed normalized stdout digest sets category to 0.
- Within-run scoring uses the median of per-round metric quantiles (p95 for L/U/M,
  p50 for IO) with exact binomial order-statistic bounds across rounds when round
  boundaries are recorded (`(1, 4)` at 4 rounds), and falls back to flat-sample
  order-statistic bounds (`l=184, u=197` at n=200; `l=90, u=100` at n=100 for p=0.95).
- Between-run noise floor: eps_c = max(2.0, 6.0 * IQR) across 8 A/A calibration scans,
  plus a pairwise A/A fence check.
- Regression rule: C^opt < H_c - eps_c or error gate trips -> exit 1.
- Raise rule: no regressions and C^pes > H_c + eps_c -> raise to C^point; never lower.
"""
from __future__ import annotations

import math
from typing import Iterable, Mapping, Sequence


GROUPS: tuple[str, ...] = (
    "HOOK_HOT",
    "HOOK_LIFECYCLE",
    "ASSETS",
    "BRIEFS",
    "CAPTURE",
    "EXTRACT",
    "INIT",
    "SUITE",
)

METRICS: tuple[str, ...] = ("L", "U", "M", "IO")

METRIC_QUANTILES: dict[str, float] = {
    "L": 0.95,
    "U": 0.95,
    "M": 0.95,
    "IO": 0.50,
}

GROUP_WEIGHTS: dict[str, float] = {
    "HOOK_HOT": 0.35,
    "HOOK_LIFECYCLE": 0.10,
    "ASSETS": 0.15,
    "BRIEFS": 0.10,
    "CAPTURE": 0.08,
    "EXTRACT": 0.10,
    "INIT": 0.04,
    "SUITE": 0.08,
}

METRIC_WEIGHTS: dict[str, float] = {
    "L": 0.50,
    "U": 0.20,
    "M": 0.15,
    "IO": 0.15,
}

METRIC_MIN_FLOOR: dict[str, float] = {
    "L": 1e-6,
    "U": 1.0,
    "M": 1.0,
    "IO": 1.0,
}


class SelectorError(ValueError):
    """Raised when a --only selector string is invalid or unknown."""


def _binom_pmf(k: int, n: int, p: float) -> float:
    if k < 0 or k > n:
        return 0.0
    if p <= 0.0:
        return 1.0 if k == 0 else 0.0
    if p >= 1.0:
        return 1.0 if k == n else 0.0
    log_c = math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
    return math.exp(log_c + k * math.log(p) + (n - k) * math.log(1.0 - p))


def order_stat_bounds(n: int, p: float, alpha: float = 0.05) -> tuple[int, int]:
    """Return 1-indexed order-statistic bounds (l, u) for a distribution-free (1-alpha) CI.

    For a quantile Q_p estimated from n sorted samples X_(1) <= ... <= X_(n):
    - l is the largest 1-indexed integer in [1, n] with P(Bin(n, p) <= l - 1) <= alpha / 2.
    - u is the smallest 1-indexed integer in [1, n] with P(Bin(n, p) >= u) <= alpha / 2,
      clamped to n when the upper tail exceeds alpha / 2.

    At p=0.95, alpha=0.05:
    - n=200 -> (184, 197)
    - n=100 -> (90, 100)
    """
    if n < 1:
        raise ValueError("sample count n must be >= 1")
    if not (0.0 < p < 1.0):
        raise ValueError("quantile p must be strictly between 0 and 1")
    if not (0.0 < alpha < 1.0):
        raise ValueError("alpha must be strictly between 0 and 1")
    if n == 1:
        return (1, 1)

    half = alpha / 2.0
    cdf = 0.0
    lower = 1
    upper = n
    found_upper = False

    for k in range(n):
        cdf += _binom_pmf(k, n, p)
        if cdf <= half + 1e-15:
            lower = k + 1
        if not found_upper and (1.0 - cdf) <= half + 1e-15:
            upper = k + 1
            found_upper = True

    if lower > upper:
        lower = upper
    return (lower, upper)


def quantile_value(sorted_values: Sequence[float], p: float) -> float:
    """Compute linear-interpolated quantile p in [0, 1] from non-empty sorted values."""
    if not sorted_values:
        raise ValueError("cannot compute quantile of empty sequence")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = p * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]))


def summarize_metric(values: Sequence[float], metric: str, alpha: float = 0.05) -> dict[str, float | int]:
    """Summarize raw samples for a single benchmark and metric."""
    if not values:
        raise ValueError(f"no samples for metric {metric}")
    if metric not in METRIC_QUANTILES:
        raise ValueError(f"unknown metric: {metric}")
    ordered = sorted(float(v) for v in values)
    p = METRIC_QUANTILES[metric]
    n = len(ordered)
    l_idx, u_idx = order_stat_bounds(n, p, alpha=alpha)
    point = quantile_value(ordered, p)
    low = min(ordered[l_idx - 1], point)
    high = max(ordered[u_idx - 1], point)
    return {
        "n": n,
        "l": l_idx,
        "u": u_idx,
        "point": point,
        "low": low,
        "high": high,
        "p50": quantile_value(ordered, 0.50),
        "p95": quantile_value(ordered, 0.95),
    }


def summarize_round_metric(
    round_values: Sequence[Sequence[float]],
    metric: str,
    alpha: float = 0.05,
) -> dict[str, object]:
    """Summarize per-round samples by taking the median of per-round quantiles.

    Computes the metric's target quantile (p95 for L/U/M, p50 for IO) inside each
    round, then estimates the median across rounds with exact binomial
    order-statistic bounds (`order_stat_bounds(n_rounds, 0.50, alpha=alpha)`).
    A short host burst confined to one round shifts one round quantile, not the
    cross-round median.
    """
    if not round_values:
        raise ValueError(f"no rounds for metric {metric}")
    if metric not in METRIC_QUANTILES:
        raise ValueError(f"unknown metric: {metric}")
    cleaned_rounds: list[list[float]] = []
    for idx, rnd in enumerate(round_values):
        vals = sorted(float(v) for v in rnd)
        if not vals:
            raise ValueError(f"no samples in round {idx} for metric {metric}")
        cleaned_rounds.append(vals)
    if len(cleaned_rounds) == 1:
        return summarize_metric(cleaned_rounds[0], metric, alpha=alpha)

    p = METRIC_QUANTILES[metric]
    round_quantiles = sorted(quantile_value(vals, p) for vals in cleaned_rounds)
    n_rounds = len(round_quantiles)
    l_idx, u_idx = order_stat_bounds(n_rounds, 0.50, alpha=alpha)
    point = quantile_value(round_quantiles, 0.50)
    low = min(round_quantiles[l_idx - 1], point)
    high = max(round_quantiles[u_idx - 1], point)

    ordered_all = sorted(v for vals in cleaned_rounds for v in vals)
    round_p95s = (
        round_quantiles
        if p == 0.95
        else sorted(quantile_value(vals, 0.95) for vals in cleaned_rounds)
    )
    return {
        "n": len(ordered_all),
        "rounds": n_rounds,
        "l": l_idx,
        "u": u_idx,
        "point": point,
        "low": low,
        "high": high,
        "p50": quantile_value(ordered_all, 0.50),
        "p95": quantile_value(round_p95s, 0.50),
        "round_quantiles": round_quantiles,
    }


def anchors_from_samples(values: Sequence[float], metric: str) -> dict[str, float]:
    """Compute frozen anchors g = 0.5 * p50 and k = 4.0 * p95 from calibration samples."""
    if not values:
        raise ValueError(f"no calibration samples for metric {metric}")
    ordered = sorted(float(v) for v in values)
    p50 = quantile_value(ordered, 0.50)
    p95 = quantile_value(ordered, 0.95)
    floor = METRIC_MIN_FLOOR.get(metric, 1e-6)
    g = max(0.5 * p50, floor)
    k = max(4.0 * p95, 8.0 * g)
    return {"g": g, "k": k, "p50": p50, "p95": p95}


def anchors_from_rounds(round_values: Sequence[Sequence[float]], metric: str) -> dict[str, float]:
    """Compute frozen anchors g = 0.5 * p50 and k = 4.0 * median(round p95) from calibration rounds."""
    if not round_values:
        raise ValueError(f"no calibration rounds for metric {metric}")
    cleaned_rounds: list[list[float]] = []
    for idx, rnd in enumerate(round_values):
        vals = sorted(float(v) for v in rnd)
        if not vals:
            raise ValueError(f"no calibration samples in round {idx} for metric {metric}")
        cleaned_rounds.append(vals)
    ordered_all = sorted(v for vals in cleaned_rounds for v in vals)
    p50 = quantile_value(ordered_all, 0.50)
    round_p95s = sorted(quantile_value(vals, 0.95) for vals in cleaned_rounds)
    p95 = quantile_value(round_p95s, 0.50)
    floor = METRIC_MIN_FLOOR.get(metric, 1e-6)
    g = max(0.5 * p50, floor)
    k = max(4.0 * p95, 8.0 * g)
    return {"g": g, "k": k, "p50": p50, "p95": p95}


def sub_score(value: float, g: float, k: float) -> float:
    """Compute s(v) = 100 * clamp(ln(k/v) / ln(k/g), 0, 1)."""
    if not (math.isfinite(g) and math.isfinite(k) and g > 0.0 and k > g):
        raise ValueError(f"invalid anchors: g={g}, k={k}")
    if not math.isfinite(value):
        return 0.0
    if value <= 0.0 or value <= g:
        return 100.0
    if value >= k:
        return 0.0
    ratio = math.log(k / value) / math.log(k / g)
    clamped = max(0.0, min(1.0, ratio))
    return 100.0 * clamped


def score_benchmark(
    sample_record: Mapping[str, object],
    bench_anchors: Mapping[str, Mapping[str, float]],
    metrics: Sequence[str] = METRICS,
) -> dict[str, object]:
    """Score one benchmark's raw sample record across requested metrics.

    `sample_record` shape:
    {
      "exit_ok": bool,
      "digest_ok": bool,
      "samples": {"L": [...], "U": [...], "M": [...], "IO": [...]},
      "round_samples": {"L": [[...], ...], ...}  # optional; used when present
    }
    """
    exit_ok = bool(sample_record.get("exit_ok", False))
    digest_ok = bool(sample_record.get("digest_ok", False))
    error_gate = (not exit_ok) or (not digest_ok)
    raw_samples = sample_record.get("samples", {})
    round_samples = sample_record.get("round_samples", {})

    scored_metrics: dict[str, dict[str, object]] = {}
    for metric in metrics:
        round_vals = round_samples.get(metric, []) if isinstance(round_samples, Mapping) else []
        vals = raw_samples.get(metric, []) if isinstance(raw_samples, Mapping) else []
        if round_vals:
            summary = summarize_round_metric(round_vals, metric)
        elif vals:
            summary = summarize_metric(vals, metric)
        else:
            summary = None
        if error_gate:
            scored_metrics[metric] = {
                "point": 0.0,
                "opt": 0.0,
                "pes": 0.0,
                "error_gate": True,
                "summary": summary,
            }
        else:
            if summary is None:
                raise ValueError(f"missing samples for metric {metric}")
            anchor = bench_anchors[metric]
            g = float(anchor["g"])
            k = float(anchor["k"])
            # Lower value -> higher score, so CI lower bound gives optimistic score
            # and CI upper bound gives pessimistic score.
            point = sub_score(float(summary["point"]), g, k)
            opt = sub_score(float(summary["low"]), g, k)
            pes = sub_score(float(summary["high"]), g, k)
            scored_metrics[metric] = {
                "point": point,
                "opt": opt,
                "pes": pes,
                "error_gate": False,
                "summary": summary,
            }
    return {
        "exit_ok": exit_ok,
        "digest_ok": digest_ok,
        "error_gate": error_gate,
        "metrics": scored_metrics,
    }


def score_categories(
    benchmarks_by_group: Mapping[str, Sequence[str]],
    sample_records: Mapping[str, Mapping[str, object]],
    anchors: Mapping[str, Mapping[str, Mapping[str, float]]],
    selected_categories: Iterable[tuple[str, str]],
) -> tuple[dict[str, dict[str, dict[str, object]]], dict[str, dict[str, object]]]:
    """Compute per-category (point, opt, pes, error_gate) and per-benchmark scores.

    Category score is the worst (minimum) benchmark in the group.
    If any benchmark in the group trips the error gate, every selected metric in
    that group is set to 0 with error_gate=True.
    """
    selected_set = set(selected_categories)
    metrics_by_group: dict[str, list[str]] = {}
    for group, metric in selected_set:
        metrics_by_group.setdefault(group, [])
        if metric not in metrics_by_group[group]:
            metrics_by_group[group].append(metric)

    bench_scores: dict[str, dict[str, object]] = {}
    categories: dict[str, dict[str, dict[str, object]]] = {}

    for group in GROUPS:
        if group not in metrics_by_group:
            continue
        group_metrics = [m for m in METRICS if m in metrics_by_group[group]]
        bench_ids = list(benchmarks_by_group.get(group, ()))
        if not bench_ids:
            raise ValueError(f"group {group} has no benchmarks configured")

        for bid in bench_ids:
            if bid not in sample_records:
                raise ValueError(f"missing sample record for benchmark {bid}")
            bench_scores[bid] = score_benchmark(sample_records[bid], anchors[bid], metrics=group_metrics)

        group_error = any(bool(bench_scores[bid]["error_gate"]) for bid in bench_ids)
        categories[group] = {}
        for metric in group_metrics:
            if group_error:
                worst_bid = next(bid for bid in bench_ids if bench_scores[bid]["error_gate"])
                categories[group][metric] = {
                    "point": 0.0,
                    "opt": 0.0,
                    "pes": 0.0,
                    "error_gate": True,
                    "worst_benchmark": worst_bid,
                }
            else:
                points = [(bench_scores[bid]["metrics"][metric]["point"], bid) for bid in bench_ids]
                opts = [bench_scores[bid]["metrics"][metric]["opt"] for bid in bench_ids]
                pess = [bench_scores[bid]["metrics"][metric]["pes"] for bid in bench_ids]
                worst_point, worst_bid = min(points, key=lambda item: (item[0], item[1]))
                categories[group][metric] = {
                    "point": float(worst_point),
                    "opt": float(min(opts)),
                    "pes": float(min(pess)),
                    "error_gate": False,
                    "worst_benchmark": worst_bid,
                }

    return categories, bench_scores


def compute_composite(
    categories: Mapping[str, Mapping[str, Mapping[str, object]]],
    group_weights: Mapping[str, float] = GROUP_WEIGHTS,
    metric_weights: Mapping[str, float] = METRIC_WEIGHTS,
) -> float | None:
    """Compute informational weighted composite score over measured categories."""
    weighted_sum = 0.0
    total_weight = 0.0
    for group, metrics_map in categories.items():
        gw = float(group_weights[group])
        for metric, entry in metrics_map.items():
            mw = float(metric_weights[metric])
            w = gw * mw
            weighted_sum += w * float(entry["point"])
            total_weight += w
    if total_weight <= 0.0:
        return None
    return weighted_sum / total_weight


def iqr(values: Sequence[float]) -> float:
    """Interquartile range Q3 - Q1."""
    if not values:
        raise ValueError("cannot compute IQR of empty sequence")
    ordered = sorted(float(v) for v in values)
    return quantile_value(ordered, 0.75) - quantile_value(ordered, 0.25)


def compute_epsilon(
    point_scores: Sequence[float],
    *,
    min_epsilon: float = 2.0,
    iqr_multiplier: float = 6.0,
) -> float:
    """Between-run noise tolerance eps_c = max(min_epsilon, iqr_multiplier * IQR)."""
    return max(float(min_epsilon), float(iqr_multiplier) * iqr(point_scores))


def calibration_pair_check(
    run_categories: Sequence[Mapping[str, Mapping[str, Mapping[str, object]]]],
    epsilons: Mapping[str, Mapping[str, float]],
    groups: Sequence[str] = GROUPS,
    metrics: Sequence[str] = METRICS,
) -> list[dict[str, object]]:
    """Verify every ordered pair (i, j) of A/A calibration runs stays inside the fence.

    Fails if run j would falsely trigger a regression (C_j^opt < C_i^point - eps_c)
    or a raise (C_j^pes > C_i^point + eps_c) against run i's point score.
    """
    failures: list[dict[str, object]] = []
    n_runs = len(run_categories)
    for group in groups:
        for metric in metrics:
            eps = float(epsilons[group][metric])
            for i in range(n_runs):
                h_i = float(run_categories[i][group][metric]["point"])
                for j in range(n_runs):
                    if i == j:
                        continue
                    cat_j = run_categories[j][group][metric]
                    opt_j = float(cat_j["opt"])
                    pes_j = float(cat_j["pes"])
                    if bool(cat_j.get("error_gate", False)):
                        failures.append(
                            {
                                "category": f"{group}.{metric}",
                                "kind": "error_gate",
                                "baseline_run": i,
                                "candidate_run": j,
                                "epsilon": eps,
                            }
                        )
                    elif opt_j < h_i - eps:
                        failures.append(
                            {
                                "category": f"{group}.{metric}",
                                "kind": "false_regression",
                                "baseline_run": i,
                                "candidate_run": j,
                                "h": h_i,
                                "opt": opt_j,
                                "epsilon": eps,
                            }
                        )
                    elif pes_j > h_i + eps:
                        failures.append(
                            {
                                "category": f"{group}.{metric}",
                                "kind": "false_raise",
                                "baseline_run": i,
                                "candidate_run": j,
                                "h": h_i,
                                "pes": pes_j,
                                "epsilon": eps,
                            }
                        )
    return failures


def evaluate_policy(
    measured_categories: Mapping[str, Mapping[str, Mapping[str, object]]],
    baseline_scores: Mapping[str, Mapping[str, float]],
    epsilons: Mapping[str, Mapping[str, float]],
    selected_categories: Iterable[tuple[str, str]],
) -> dict[str, object]:
    """Judge measured categories against baseline high-water marks.

    Rules:
    - Regresses when C^opt < H_c - eps_c or error_gate trips.
    - Any regression -> exit 1 and zero marks raised.
    - Otherwise, raise category c to C^point when C^pes > H_c + eps_c.
    - Non-raised and unmeasured marks stay untouched (never lowered).
    """
    selected = set(selected_categories)
    regressed: list[str] = []
    candidate_raises: list[tuple[str, str, float]] = []
    verdicts: dict[str, dict[str, dict[str, object]]] = {}

    for group in GROUPS:
        verdicts[group] = {}
        for metric in METRICS:
            h_val = float(baseline_scores[group][metric])
            eps = float(epsilons[group][metric])
            if (group, metric) not in selected:
                verdicts[group][metric] = {
                    "status": "not measured",
                    "baseline": h_val,
                    "epsilon": eps,
                }
                continue
            cat = measured_categories[group][metric]
            point = float(cat["point"])
            opt = float(cat["opt"])
            pes = float(cat["pes"])
            error_gate = bool(cat.get("error_gate", False))

            if error_gate or (opt < h_val - eps):
                regressed.append(f"{group}.{metric}")
                status = "regression"
            elif pes > h_val + eps:
                candidate_raises.append((group, metric, point))
                status = "raise"
            else:
                status = "ok"

            verdicts[group][metric] = {
                "status": status,
                "baseline": h_val,
                "epsilon": eps,
                "point": point,
                "opt": opt,
                "pes": pes,
                "error_gate": error_gate,
                "worst_benchmark": cat.get("worst_benchmark"),
            }

    updated_scores: dict[str, dict[str, float]] = {
        group: {metric: float(baseline_scores[group][metric]) for metric in METRICS}
        for group in GROUPS
    }
    raised: list[str] = []

    if regressed:
        # Never raise any mark when any category regressed.
        for group, metric, _ in candidate_raises:
            verdicts[group][metric]["status"] = "ok"
        exit_code = 1
    else:
        exit_code = 0
        for group, metric, point in candidate_raises:
            # High-water marks are never lowered.
            old = updated_scores[group][metric]
            if point > old:
                updated_scores[group][metric] = point
                raised.append(f"{group}.{metric}")
            else:
                verdicts[group][metric]["status"] = "ok"

    return {
        "exit_code": exit_code,
        "regressed": sorted(regressed),
        "raised": sorted(raised),
        "verdicts": verdicts,
        "updated_scores": updated_scores,
        "changed": bool(raised),
    }


def parse_selectors(
    only: str | None = None,
    *,
    quick: bool = False,
    groups: Sequence[str] = GROUPS,
    metrics: Sequence[str] = METRICS,
) -> set[tuple[str, str]]:
    """Parse --only and --quick into a set of (group, metric) pairs."""
    group_set = set(groups)
    metric_set = set(metrics)

    if only is not None and quick:
        raise SelectorError("cannot combine --only with --quick")

    if quick:
        return {(g, m) for g in groups if g != "SUITE" for m in metrics}

    if only is None:
        return {(g, m) for g in groups for m in metrics}

    raw_tokens = [tok.strip() for tok in only.split(",")]
    if not raw_tokens or any(not tok for tok in raw_tokens):
        raise SelectorError("empty selector in --only")

    selected: set[tuple[str, str]] = set()
    for token in raw_tokens:
        if "." in token:
            parts = token.split(".")
            if len(parts) != 2:
                raise SelectorError("invalid selector format in --only")
            grp, met = parts
            if grp not in group_set or met not in metric_set:
                raise SelectorError("unknown category selector in --only")
            selected.add((grp, met))
        else:
            if token not in group_set:
                raise SelectorError("unknown group selector in --only")
            for met in metrics:
                selected.add((token, met))

    return selected
