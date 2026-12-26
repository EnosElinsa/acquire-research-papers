from __future__ import annotations

import csv
import io
import json
import math
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

from acquire_research_papers.artifacts import (
    atomic_write_bytes,
    sanitize_artifact_value,
    sha256_bytes,
    sha256_file,
)
from acquire_research_papers.discovery.contracts import (
    CandidateMetadata,
    CandidatePage,
    CoverageSlice,
    DiscoveryBatch,
    DiscoveryDiagnostic,
    DiscoveryRequest,
    VenueScope,
)
from acquire_research_papers.discovery.coordinator import candidate_identity, merge_candidates
from acquire_research_papers.discovery.evidence import EvidencePacket, evaluate_prefilter
from acquire_research_papers.models import PaperStatus

__all__ = ["CandidateMetadata", "CandidatePage"]

_MAX_QUOTA_OPTIMIZATION_STATES = 25_000


@dataclass(frozen=True)
class ScreeningDecision:
    candidate: CandidateMetadata
    status: PaperStatus
    reasons: tuple[str, ...]


class ScreeningGate:
    def __init__(self, *, auto_threshold: float = 0.85, review_threshold: float = 0.65) -> None:
        self.auto_threshold = auto_threshold
        self.review_threshold = review_threshold

    def decide(self, candidate: CandidateMetadata) -> ScreeningDecision:
        if not candidate.hard_gates_passed:
            return ScreeningDecision(candidate, PaperStatus.REJECTED, ("hard_gate_failed",))
        evidence = set(candidate.evidence_fields)
        has_auto_evidence = {"title", "abstract"}.issubset(evidence)
        if candidate.relevance_score >= self.auto_threshold and has_auto_evidence:
            return ScreeningDecision(candidate, PaperStatus.AUTO_ACCEPTED, ("high_confidence",))
        if candidate.relevance_score >= self.review_threshold:
            reasons = []
            if candidate.relevance_score < self.auto_threshold:
                reasons.append("relevance_below_auto_threshold")
            if not has_auto_evidence:
                reasons.append("insufficient_evidence_for_auto_accept")
            return ScreeningDecision(
                candidate,
                PaperStatus.PENDING_REVIEW,
                tuple(reasons or ["screening_ambiguous"]),
            )
        return ScreeningDecision(candidate, PaperStatus.REJECTED, ("relevance_below_review_threshold",))


@dataclass(frozen=True)
class CorpusPlan:
    auto_accepted: tuple[CandidateMetadata, ...]
    pending_review: tuple[CandidateMetadata, ...]
    rejected: tuple[CandidateMetadata, ...]
    not_selected: tuple[CandidateMetadata, ...]
    decisions: tuple[ScreeningDecision, ...]
    shortfall: int
    quota_shortfalls: tuple[str, ...] = ()


class CorpusPlanner:
    def __init__(self, spec: dict[str, Any], *, gate: ScreeningGate | None = None) -> None:
        self.spec = spec
        self.gate = gate or ScreeningGate()

    def _rank(self, candidate: CandidateMetadata) -> tuple[int, int, float, str]:
        priority = self.spec.get("scope", {}).get("years", {}).get("priority", [])
        year_rank = priority.index(candidate.year) if candidate.year in priority else len(priority)
        try:
            publication_rank = -date.fromisoformat(candidate.publication_date or "").toordinal()
        except ValueError:
            publication_rank = -candidate.year * 366
        return (year_rank, publication_rank, -candidate.relevance_score, candidate.key)

    @staticmethod
    def _matches_group(candidate: CandidateMetadata, group: dict[str, Any]) -> bool:
        venues = {str(value).casefold() for value in group.get("venues", [])}
        years = set(group.get("years", []))
        publication_types = {
            _normalized_publication_type(str(value))
            for value in group.get("publication_types", [])
        }
        recent_from = group.get("_recent_from")
        recent_matches = True
        if recent_from:
            recent_matches = CorpusPlanner._is_recent(
                candidate,
                date.fromisoformat(str(recent_from)),
            )
        return (not venues or candidate.venue.casefold() in venues) and (
            not years or candidate.year in years
        ) and (
            not publication_types
            or _normalized_publication_type(candidate.publication_type or "")
            in publication_types
        ) and recent_matches

    def _group_count(
        self,
        selected: list[CandidateMetadata],
        group: dict[str, Any],
    ) -> int:
        return sum(self._matches_group(candidate, group) for candidate in selected)

    def _can_add(
        self,
        selected: list[CandidateMetadata],
        candidate: CandidateMetadata,
    ) -> bool:
        for group in self.spec.get("quotas", {}).get("groups", []):
            group_maximum = group.get("maximum")
            if group_maximum is None or not self._matches_group(candidate, group):
                continue
            if self._group_count(selected, group) >= int(group_maximum):
                return False
        return True

    def _solve_quota_selection(
        self,
        candidates: list[CandidateMetadata],
        groups: list[dict[str, Any]],
        target_size: int,
    ) -> tuple[CandidateMetadata, ...] | None:
        """Solve exact cardinality and overlapping quotas by signature search."""
        if target_size < 0 or target_size > len(candidates):
            return None
        if not groups:
            return tuple(candidates[:target_size])
        minimums = tuple(int(group.get("minimum", 0)) for group in groups)
        maximums = tuple(
            int(group["maximum"]) if group.get("maximum") is not None else None
            for group in groups
        )
        bounds = tuple(
            maximum if maximum is not None else minimum
            for minimum, maximum in zip(minimums, maximums, strict=True)
        )
        buckets: dict[tuple[bool, ...], list[CandidateMetadata]] = {}
        for candidate in candidates:
            signature = tuple(
                self._matches_group(candidate, group) for group in groups
            )
            buckets.setdefault(signature, []).append(candidate)
        availability = tuple(
            sum(len(bucket) for signature, bucket in buckets.items() if signature[index])
            for index in range(len(groups))
        )

        def signature_order(signature: tuple[bool, ...]) -> tuple[Any, ...]:
            required_availability = [
                availability[index]
                for index, matches in enumerate(signature)
                if matches and minimums[index] > 0
            ]
            return (
                0 if required_availability else 1,
                min(required_availability, default=len(candidates) + 1),
                -sum(signature),
                self._rank(buckets[signature][0]),
            )

        signatures = tuple(sorted(buckets, key=signature_order))
        capacities = tuple(
            min(len(buckets[signature]), target_size) for signature in signatures
        )
        preferred_candidates = {id(candidate) for candidate in candidates[:target_size]}
        preferred_quantities = tuple(
            sum(id(candidate) in preferred_candidates for candidate in buckets[signature])
            for signature in signatures
        )
        rank_positions = {
            id(candidate): index + 1 for index, candidate in enumerate(candidates)
        }
        prefix_costs: list[tuple[int, ...]] = []
        for signature, capacity in zip(signatures, capacities, strict=True):
            costs = [0]
            for candidate in buckets[signature][:capacity]:
                costs.append(costs[-1] + rank_positions[id(candidate)])
            prefix_costs.append(tuple(costs))
        remaining_total = [0] * (len(signatures) + 1)
        remaining_by_group = [
            [0 for _ in groups] for _ in range(len(signatures) + 1)
        ]
        suffix_rank_costs: list[tuple[int, ...]] = [()] * (len(signatures) + 1)
        suffix_rank_costs[-1] = (0,)
        suffix_positions: list[int] = []
        for index in range(len(signatures) - 1, -1, -1):
            remaining_total[index] = remaining_total[index + 1] + capacities[index]
            remaining_by_group[index] = remaining_by_group[index + 1].copy()
            for group_index, matches in enumerate(signatures[index]):
                if matches:
                    remaining_by_group[index][group_index] += capacities[index]
            suffix_positions.extend(
                rank_positions[id(candidate)]
                for candidate in buckets[signatures[index]][: capacities[index]]
            )
            suffix_positions.sort()
            del suffix_positions[target_size:]
            costs = [0]
            for position in suffix_positions:
                costs.append(costs[-1] + position)
            suffix_rank_costs[index] = tuple(costs)

        def state_is_reachable(
            index: int,
            selected_total: int,
            counts: tuple[int, ...],
        ) -> bool:
            if selected_total > target_size:
                return False
            if selected_total + remaining_total[index] < target_size:
                return False
            if any(
                count + remaining_by_group[index][group_index] < minimum
                for group_index, (count, minimum) in enumerate(
                    zip(counts, minimums, strict=True)
                )
            ):
                return False
            return True

        def quantity_options(
            index: int,
            selected_total: int,
            counts: tuple[int, ...],
        ) -> tuple[int, ...]:
            signature = signatures[index]
            minimum_quantity = max(
                0,
                target_size - selected_total - remaining_total[index + 1],
            )
            maximum_quantity = min(
                capacities[index],
                target_size - selected_total,
            )
            for group_index, (matches, minimum, maximum, count) in enumerate(
                zip(signature, minimums, maximums, counts, strict=True)
            ):
                if matches and maximum is not None:
                    maximum_quantity = min(maximum_quantity, maximum - count)
                if matches:
                    minimum_quantity = max(
                        minimum_quantity,
                        minimum - count - remaining_by_group[index + 1][group_index],
                    )
            if minimum_quantity > maximum_quantity:
                return ()

            preferred = min(
                maximum_quantity,
                max(minimum_quantity, preferred_quantities[index]),
            )
            return tuple(
                sorted(
                    range(minimum_quantity, maximum_quantity + 1),
                    key=lambda quantity: (abs(quantity - preferred), -quantity),
                )
            )

        initial_state = (0, 0, tuple(0 for _ in groups))
        stack = [initial_state]
        parents: dict[
            tuple[int, int, tuple[int, ...]],
            tuple[tuple[int, int, tuple[int, ...]], int] | None,
        ] = {initial_state: None}
        solved_state: tuple[int, int, tuple[int, ...]] | None = None
        while stack:
            state = stack.pop()
            index, selected_total, counts = state
            if not state_is_reachable(index, selected_total, counts):
                continue
            if index == len(signatures):
                if selected_total == target_size:
                    solved_state = state
                    break
                continue
            signature = signatures[index]
            children = []
            for quantity in quantity_options(index, selected_total, counts):
                next_counts = tuple(
                    min(bound, count + quantity * int(matches))
                    for bound, count, matches in zip(
                        bounds,
                        counts,
                        signature,
                        strict=True,
                    )
                )
                child = (
                    index + 1,
                    selected_total + quantity,
                    next_counts,
                )
                if child in parents:
                    continue
                parents[child] = (state, quantity)
                children.append(child)
            stack.extend(reversed(children))

        if solved_state is None:
            return None
        reversed_solution = []
        cursor = solved_state
        while (link := parents[cursor]) is not None:
            parent, quantity = link
            reversed_solution.append(quantity)
            cursor = parent
        solution = tuple(reversed(reversed_solution))

        def solution_key(quantities: tuple[int, ...]) -> tuple[int, tuple[int, ...]]:
            positions = tuple(
                sorted(
                    rank_positions[id(candidate)]
                    for signature, quantity in zip(
                        signatures,
                        quantities,
                        strict=True,
                    )
                    for candidate in buckets[signature][:quantity]
                )
            )
            return (sum(positions), positions)

        best_solution = solution
        best_key = solution_key(solution)
        unconstrained_cost = suffix_rank_costs[0][target_size]
        if best_key[0] != unconstrained_cost:
            lowest_state_cost: dict[tuple[int, int, tuple[int, ...]], int] = {}
            optimize_stack: list[
                tuple[int, int, tuple[int, ...], int, tuple[int, ...]]
            ] = [(0, 0, tuple(0 for _ in groups), 0, ())]
            optimized_states = 0
            while (
                optimize_stack
                and optimized_states < _MAX_QUOTA_OPTIMIZATION_STATES
            ):
                optimized_states += 1
                index, selected_total, counts, cost, used = optimize_stack.pop()
                needed = target_size - selected_total
                if needed < 0 or needed >= len(suffix_rank_costs[index]):
                    continue
                if cost + suffix_rank_costs[index][needed] > best_key[0]:
                    continue
                if any(
                    count + remaining_by_group[index][group_index] < minimum
                    for group_index, (count, minimum) in enumerate(
                        zip(counts, minimums, strict=True)
                    )
                ):
                    continue
                state = (index, selected_total, counts)
                previous_cost = lowest_state_cost.get(state)
                if previous_cost is not None and cost > previous_cost:
                    continue
                if previous_cost is None or cost < previous_cost:
                    lowest_state_cost[state] = cost
                if index == len(signatures):
                    if selected_total != target_size:
                        continue
                    key = solution_key(used)
                    if key < best_key:
                        best_key = key
                        best_solution = used
                    continue

                signature = signatures[index]
                minimum_quantity = max(
                    0,
                    target_size - selected_total - remaining_total[index + 1],
                )
                maximum_quantity = min(
                    capacities[index],
                    target_size - selected_total,
                )
                for group_index, (matches, minimum, maximum, count) in enumerate(
                    zip(signature, minimums, maximums, counts, strict=True)
                ):
                    if matches and maximum is not None:
                        maximum_quantity = min(maximum_quantity, maximum - count)
                    if matches:
                        minimum_quantity = max(
                            minimum_quantity,
                            minimum
                            - count
                            - remaining_by_group[index + 1][group_index],
                        )
                if minimum_quantity > maximum_quantity:
                    continue

                preferred = min(
                    maximum_quantity,
                    max(minimum_quantity, preferred_quantities[index]),
                )

                def branch_key(quantity: int) -> tuple[int, int, int]:
                    remaining_needed = target_size - selected_total - quantity
                    lower_cost = (
                        prefix_costs[index][quantity]
                        + suffix_rank_costs[index + 1][remaining_needed]
                    )
                    return (lower_cost, abs(quantity - preferred), -quantity)

                optimize_children: list[tuple[int, int, tuple[int, ...], int, tuple[int, ...]]] = []
                for quantity in sorted(
                    range(minimum_quantity, maximum_quantity + 1),
                    key=branch_key,
                ):
                    next_counts = tuple(
                        min(bound, count + quantity * int(matches))
                        for bound, count, matches in zip(
                            bounds,
                            counts,
                            signature,
                            strict=True,
                        )
                    )
                    optimize_children.append(
                        (
                            index + 1,
                            selected_total + quantity,
                            next_counts,
                            cost + prefix_costs[index][quantity],
                            (*used, quantity),
                        )
                    )
                optimize_stack.extend(reversed(optimize_children))

        selected = [
            candidate
            for signature, count in zip(signatures, best_solution, strict=True)
            for candidate in buckets[signature][:count]
        ]
        return tuple(sorted(selected, key=self._rank))

    def _best_effort_quota_selection(
        self,
        candidates: list[CandidateMetadata],
        groups: list[dict[str, Any]],
        target_size: int,
    ) -> tuple[CandidateMetadata, ...] | None:
        """Minimize aggregate quota deficit, then rank, at one cardinality."""
        minimums = tuple(int(group.get("minimum", 0)) for group in groups)
        maximums = tuple(
            int(group["maximum"]) if group.get("maximum") is not None else None
            for group in groups
        )
        maximum_only_groups = [{**group, "minimum": 0} for group in groups]
        incumbent = self._solve_quota_selection(
            candidates,
            maximum_only_groups,
            target_size,
        )
        if incumbent is None:
            return None

        bounds = tuple(
            maximum if maximum is not None else minimum
            for minimum, maximum in zip(minimums, maximums, strict=True)
        )
        buckets: dict[tuple[bool, ...], list[CandidateMetadata]] = {}
        for candidate in candidates:
            signature = tuple(
                self._matches_group(candidate, group) for group in groups
            )
            buckets.setdefault(signature, []).append(candidate)
        signatures = tuple(
            sorted(
                buckets,
                key=lambda signature: self._rank(buckets[signature][0]),
            )
        )
        capacities = tuple(
            min(len(buckets[signature]), target_size) for signature in signatures
        )
        rank_positions = {
            id(candidate): index + 1 for index, candidate in enumerate(candidates)
        }
        prefix_costs: list[tuple[int, ...]] = []
        for signature, capacity in zip(signatures, capacities, strict=True):
            costs = [0]
            for candidate in buckets[signature][:capacity]:
                costs.append(costs[-1] + rank_positions[id(candidate)])
            prefix_costs.append(tuple(costs))
        preferred_candidates = {id(candidate) for candidate in candidates[:target_size]}
        preferred_quantities = tuple(
            sum(id(candidate) in preferred_candidates for candidate in buckets[signature])
            for signature in signatures
        )
        remaining_total = [0] * (len(signatures) + 1)
        remaining_by_group = [
            [0 for _ in groups] for _ in range(len(signatures) + 1)
        ]
        suffix_rank_costs: list[tuple[int, ...]] = [()] * (len(signatures) + 1)
        suffix_rank_costs[-1] = (0,)
        suffix_positions: list[int] = []
        for index in range(len(signatures) - 1, -1, -1):
            remaining_total[index] = remaining_total[index + 1] + capacities[index]
            remaining_by_group[index] = remaining_by_group[index + 1].copy()
            for group_index, matches in enumerate(signatures[index]):
                if matches:
                    remaining_by_group[index][group_index] += capacities[index]
            suffix_positions.extend(
                rank_positions[id(candidate)]
                for candidate in buckets[signatures[index]][: capacities[index]]
            )
            suffix_positions.sort()
            del suffix_positions[target_size:]
            costs = [0]
            for position in suffix_positions:
                costs.append(costs[-1] + position)
            suffix_rank_costs[index] = tuple(costs)

        def deficit(counts: tuple[int, ...]) -> int:
            return sum(
                max(0, minimum - count)
                for minimum, count in zip(minimums, counts, strict=True)
            )

        def deficit_lower_bound(
            index: int,
            counts: tuple[int, ...],
            needed: int,
        ) -> int:
            current = tuple(
                max(0, minimum - count)
                for minimum, count in zip(minimums, counts, strict=True)
            )
            contributions = sorted(
                (
                    sum(
                        matches and current[group_index] > 0
                        for group_index, matches in enumerate(signature)
                    )
                    for signature, capacity in zip(
                        signatures[index:],
                        capacities[index:],
                        strict=True,
                    )
                    for _ in range(capacity)
                ),
                reverse=True,
            )
            return max(0, sum(current) - sum(contributions[:needed]))

        incumbent_counts = tuple(
            sum(self._matches_group(candidate, group) for candidate in incumbent)
            for group in groups
        )
        incumbent_positions = tuple(
            sorted(rank_positions[id(candidate)] for candidate in incumbent)
        )
        best_key = (
            deficit(incumbent_counts),
            sum(incumbent_positions),
            incumbent_positions,
        )
        initial_counts = tuple(0 for _ in groups)
        if deficit_lower_bound(0, initial_counts, target_size) == best_key[0]:
            return incumbent

        best_solution: tuple[int, ...] | None = None
        lowest_state_cost: dict[tuple[int, int, tuple[int, ...]], int] = {}
        stack: list[tuple[int, int, tuple[int, ...], int, tuple[int, ...]]] = [
            (0, 0, initial_counts, 0, ())
        ]
        optimized_states = 0
        while stack and optimized_states < _MAX_QUOTA_OPTIMIZATION_STATES:
            optimized_states += 1
            index, selected_total, counts, cost, used = stack.pop()
            needed = target_size - selected_total
            if needed < 0 or selected_total + remaining_total[index] < target_size:
                continue
            shortfall_bound = deficit_lower_bound(index, counts, needed)
            if shortfall_bound > best_key[0]:
                continue
            if (
                shortfall_bound == best_key[0]
                and cost + suffix_rank_costs[index][needed] > best_key[1]
            ):
                continue
            state = (index, selected_total, counts)
            previous_cost = lowest_state_cost.get(state)
            if previous_cost is not None and cost > previous_cost:
                continue
            if previous_cost is None or cost < previous_cost:
                lowest_state_cost[state] = cost
            if index == len(signatures):
                if selected_total != target_size:
                    continue
                positions = tuple(
                    sorted(
                        rank_positions[id(candidate)]
                        for signature, quantity in zip(
                            signatures,
                            used,
                            strict=True,
                        )
                        for candidate in buckets[signature][:quantity]
                    )
                )
                key = (deficit(counts), sum(positions), positions)
                if key < best_key:
                    best_key = key
                    best_solution = used
                continue

            signature = signatures[index]
            minimum_quantity = max(
                0,
                target_size - selected_total - remaining_total[index + 1],
            )
            maximum_quantity = min(
                capacities[index],
                target_size - selected_total,
            )
            for matches, maximum, count in zip(
                signature,
                maximums,
                counts,
                strict=True,
            ):
                if matches and maximum is not None:
                    maximum_quantity = min(maximum_quantity, maximum - count)
            if minimum_quantity > maximum_quantity:
                continue
            preferred = min(
                maximum_quantity,
                max(minimum_quantity, preferred_quantities[index]),
            )

            children = []
            for quantity in range(minimum_quantity, maximum_quantity + 1):
                next_counts = tuple(
                    min(bound, count + quantity * int(matches))
                    for bound, count, matches in zip(
                        bounds,
                        counts,
                        signature,
                        strict=True,
                    )
                )
                remaining_needed = target_size - selected_total - quantity
                child_shortfall = deficit_lower_bound(
                    index + 1,
                    next_counts,
                    remaining_needed,
                )
                child = (
                    index + 1,
                    selected_total + quantity,
                    next_counts,
                    cost + prefix_costs[index][quantity],
                    (*used, quantity),
                )
                order = (
                    child_shortfall,
                    prefix_costs[index][quantity]
                    + suffix_rank_costs[index + 1][remaining_needed],
                    abs(quantity - preferred),
                    -quantity,
                )
                children.append((order, child))
            children.sort(key=lambda item: item[0])
            stack.extend(child for _, child in reversed(children))

        if best_solution is None:
            return incumbent
        selected = [
            candidate
            for signature, quantity in zip(signatures, best_solution, strict=True)
            for candidate in buckets[signature][:quantity]
        ]
        return tuple(sorted(selected, key=self._rank))

    @staticmethod
    def _is_recent(candidate: CandidateMetadata, start: date) -> bool:
        if not candidate.publication_date:
            return False
        try:
            return date.fromisoformat(candidate.publication_date) >= start
        except ValueError:
            return False

    def select(self, candidates: Iterable[CandidateMetadata]) -> CorpusPlan:
        decisions = tuple(self.gate.decide(candidate) for candidate in candidates)
        auto_pool = sorted(
            (decision.candidate for decision in decisions if decision.status is PaperStatus.AUTO_ACCEPTED),
            key=self._rank,
        )
        pending = tuple(
            sorted(
                (
                    decision.candidate
                    for decision in decisions
                    if decision.status is PaperStatus.PENDING_REVIEW
                ),
                key=self._rank,
            )
        )
        rejected = tuple(
            sorted(
                (decision.candidate for decision in decisions if decision.status is PaperStatus.REJECTED),
                key=self._rank,
            )
        )
        target = self.spec.get("target", {})
        minimum = int(target.get("minimum", 0))
        preferred = int(target.get("preferred", target.get("maximum", len(auto_pool))))
        maximum = int(target.get("maximum", max(preferred, len(auto_pool))))
        goal = min(preferred, maximum)
        planned_total = min(goal, len(auto_pool))

        selected: list[CandidateMetadata] = []
        selected_keys: set[str] = set()
        groups = self.spec.get("quotas", {}).get("groups", [])

        def add(candidate: CandidateMetadata) -> bool:
            if (
                candidate.key in selected_keys
                or len(selected) >= maximum
                or not self._can_add(selected, candidate)
            ):
                return False
            selected.append(candidate)
            selected_keys.add(candidate.key)
            return True

        recent_window = self.spec.get("quotas", {}).get("recent_window")
        recent_start: date | None = None
        recent_ratio = 0.0
        if recent_window:
            recent_start = date.fromisoformat(str(recent_window["from"]))
            recent_ratio = float(recent_window["minimum_ratio"])

        solved: tuple[CandidateMetadata, ...] | None = None
        smallest_target = min(minimum, planned_total)
        for target_size in range(planned_total, smallest_target - 1, -1):
            quota_groups = list(groups)
            if recent_start is not None:
                quota_groups.append(
                    {
                        "name": "__recent__",
                        "minimum": math.ceil(target_size * recent_ratio),
                        "_recent_from": recent_start.isoformat(),
                    }
                )
            solved = self._solve_quota_selection(
                auto_pool,
                quota_groups,
                target_size,
            )
            if solved is not None:
                break

        if solved is not None:
            for candidate in solved:
                add(candidate)
        else:
            for target_size in range(planned_total, -1, -1):
                quota_groups = list(groups)
                if recent_start is not None:
                    quota_groups.append(
                        {
                            "name": "__recent__",
                            "minimum": math.ceil(target_size * recent_ratio),
                            "_recent_from": recent_start.isoformat(),
                        }
                    )
                solved = self._best_effort_quota_selection(
                    auto_pool,
                    quota_groups,
                    target_size,
                )
                if solved is not None:
                    break
            for candidate in solved or ():
                add(candidate)
        selected.sort(key=self._rank)
        overflow = tuple(candidate for candidate in auto_pool if candidate.key not in selected_keys)

        quota_shortfalls: list[str] = []
        for group in groups:
            missing = max(0, int(group.get("minimum", 0)) - self._group_count(selected, group))
            if missing:
                quota_shortfalls.append(f"group:{group.get('name', '')}:{missing}")
        if recent_start is not None:
            required_recent = math.ceil(len(selected) * recent_ratio)
            actual_recent = sum(self._is_recent(item, recent_start) for item in selected)
            if actual_recent < required_recent:
                quota_shortfalls.append(f"recent:{required_recent - actual_recent}")
        global_shortfall = max(0, minimum - len(selected))
        if global_shortfall:
            quota_shortfalls.append(f"global:{global_shortfall}")
        return CorpusPlan(
            auto_accepted=tuple(selected),
            pending_review=pending,
            rejected=rejected,
            not_selected=overflow,
            decisions=decisions,
            shortfall=global_shortfall,
            quota_shortfalls=tuple(quota_shortfalls),
        )

    def select_accepted(self, candidates: Iterable[CandidateMetadata]) -> CorpusPlan:
        """Apply quotas to candidates already accepted by semantic review."""
        accepted = (
            replace(candidate, relevance_score=1.0)
            for candidate in candidates
        )
        return self.select(accepted)


def _normalized(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold()))


def _normalized_publication_type(value: str) -> str:
    normalized = _normalized(value)
    if normalized in {"full", "main"}:
        return "proceedings article"
    return normalized


class CorpusDiscoverer:
    """Conservative lexical gating over one or more candidate-only clients."""

    def __init__(self, searchers: Iterable[Callable[[str, int], Iterable[CandidateMetadata]]]) -> None:
        self.searchers = tuple(searchers)

    @staticmethod
    def _screen(candidate: CandidateMetadata, spec: dict[str, Any]) -> CandidateMetadata:
        scope = spec.get("scope", {})
        years = set(scope.get("years", {}).get("include", []))
        venue_records = scope.get("venues", [])
        normalized_venue = _normalized(candidate.venue)
        matching_venues = [
            record
            for record in venue_records
            if normalized_venue
            in {
                _normalized(name)
                for name in [record.get("name", ""), *record.get("aliases", [])]
                if name
            }
        ]
        publication_types = scope.get("publication_types", {})
        included_types = {
            _normalized_publication_type(value)
            for value in publication_types.get("include", [])
        }
        excluded_types = {
            _normalized_publication_type(value)
            for value in publication_types.get("exclude", [])
        }
        topics = scope.get("topics", {})
        include_terms = [*topics.get("include", []), *topics.get("synonyms", [])]
        prefilter = evaluate_prefilter(candidate, spec)
        if not include_terms:
            score = max(candidate.relevance_score, 0.85)
        elif any(signal.startswith("title:") for signal in prefilter.signals):
            score = max(candidate.relevance_score, 0.95)
        elif prefilter.signals:
            score = max(candidate.relevance_score, 0.86)
        else:
            score = min(candidate.relevance_score, 0.64)

        publication_type = _normalized_publication_type(candidate.publication_type or "")
        hard_gates = candidate.hard_gates_passed
        hard_gates &= not years or candidate.year in years
        hard_gates &= not venue_records or bool(matching_venues)
        hard_gates &= not matching_venues or any(
            not record.get("years") or candidate.year in set(record.get("years", ()))
            for record in matching_venues
        )
        hard_gates &= not included_types or publication_type in included_types
        hard_gates &= publication_type not in excluded_types
        hard_gates &= not prefilter.exclusion_signals
        return replace(candidate, relevance_score=score, hard_gates_passed=hard_gates)

    def __call__(self, spec: dict[str, Any]) -> list[CandidateMetadata]:
        topic_scope = spec.get("scope", {}).get("topics", {})
        queries = list(topic_scope.get("include", [])) or [str(spec.get("name", ""))]
        rows = int(spec.get("target", {}).get("maximum", 100))
        discovered: dict[str, CandidateMetadata] = {}
        for query in queries:
            if not query.strip():
                continue
            for searcher in self.searchers:
                for candidate in searcher(query, rows):
                    screened = self._screen(candidate, spec)
                    previous = discovered.get(screened.key)
                    if previous is None or screened.relevance_score > previous.relevance_score:
                        discovered[screened.key] = screened
        return list(discovered.values())


@dataclass(frozen=True)
class CorpusDiscoveryResult:
    status: str
    candidates_path: Path
    evidence_path: Path
    pending_metadata_path: Path | None
    diagnostics_path: Path
    coverage_path: Path
    request_path: Path
    manifest_path: Path
    reviewable: int
    pending_metadata: int
    hard_gate_failed: int
    coverage_incomplete: int
    # Complete slices whose source may still be missing records, e.g. possible_upstream_lag.
    coverage_warnings: tuple[DiscoveryDiagnostic, ...] = ()
    needs_query_source: bool = False


# Diagnostics that warn about a complete slice rather than fail it.
COVERAGE_WARNING_CODES = frozenset({"possible_upstream_lag"})
# Checkpoint labels and diagnostic phases of abstract enrichment (DoiBatchEnrichmentProvider
# and the coordinator's enricher loop); a rerun with pending abstracts repeats that step.
ENRICHMENT_LABEL_SUFFIX = ":doi-batch"
ENRICHMENT_PHASES = frozenset({"doi-enrichment", "enrich"})


_CHECKPOINT_FILES = {
    "candidates": "candidates.jsonl",
    "evidence_packets": "evidence-packets.jsonl",
    "coverage": "coverage.jsonl",
    "discovery_errors_file": "discovery-errors.jsonl",
}
_PENDING_FILE = "pending-metadata.csv"
_MANIFEST_FILE = "discovery-manifest.json"


@contextmanager
def _checkpoint_write(root: Path) -> Iterator[None]:
    """Restore the previous checkpoint if any of the atomic file writes fail."""
    names = (*_CHECKPOINT_FILES.values(), _PENDING_FILE, _MANIFEST_FILE)
    backup = Path(tempfile.mkdtemp(prefix=".arp-checkpoint-", dir=root))
    keep_backup = False
    try:
        for name in names:
            if (root / name).is_file():
                shutil.copy2(root / name, backup / name)
        try:
            yield
        except BaseException:
            for name in names:
                try:
                    if (backup / name).is_file():
                        (backup / name).replace(root / name)
                    else:
                        (root / name).unlink(missing_ok=True)
                except OSError:
                    # A locked target must not prevent restoring the remaining files.
                    keep_backup = True
            if keep_backup:
                raise OSError(f"discovery rollback incomplete; remaining backups in {backup.name}")
            raise
    finally:
        if not keep_backup:
            shutil.rmtree(backup)


def _discovery_status(incomplete: int, pending: int) -> str:
    if incomplete:
        return "coverage_incomplete"
    return "metadata_pending" if pending else "review_required"


def _checkpoint(root: Path) -> dict[str, Any]:
    """Validate all resumable files before reading even one record as a seed."""
    for name in ("review-manifest.json", "selection-manifest.json"):
        if (root / name).exists() or (root / name).is_symlink():
            raise ValueError("corpus review is frozen; use a new discovery output directory")
    manifest_path = root / _MANIFEST_FILE
    outputs = (*_CHECKPOINT_FILES.values(), _PENDING_FILE)
    for name in ("request-spec.json", _MANIFEST_FILE, *outputs):
        path = root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"invalid discovery artifact: {name}")
    if not manifest_path.is_file():
        if any((root / name).exists() for name in outputs):
            raise ValueError("missing discovery manifest; use a new output directory")
        return {}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != 2
        or manifest.get("phase") != "discovery"
        or manifest.get("request") != "request-spec.json"
    ):
        raise ValueError("invalid discovery manifest")
    for field, name in _CHECKPOINT_FILES.items():
        path = root / name
        if manifest.get(field) != name or not path.is_file():
            raise ValueError(f"invalid or missing discovery artifact: {name}")
        key = field.removesuffix("_file") + "_sha256"
        # Earlier schema 2 runs recorded the diagnostic count only.
        if field == "discovery_errors_file" and key not in manifest:
            continue
        if manifest.get(key) != sha256_file(path):
            raise ValueError(f"discovery artifact hash mismatch: {name}")
    for key in ("candidate_count", "reviewable", "hard_gate_failed", "pending_metadata",
                "coverage_incomplete", "discovery_errors"):
        if type(manifest.get(key)) is not int or manifest[key] < 0:
            raise ValueError(f"invalid discovery count: {key}")
    expected_pending = _PENDING_FILE if manifest["pending_metadata"] else None
    if manifest.get("pending_metadata_file") != expected_pending:
        raise ValueError("invalid pending metadata filename")
    if manifest["pending_metadata"]:
        pending = root / _PENDING_FILE
        if not pending.is_file() or (
            "pending_metadata_sha256" in manifest
            and sha256_file(pending) != manifest["pending_metadata_sha256"]
        ):
            raise ValueError("missing or changed pending metadata")
    elif (root / _PENDING_FILE).exists():
        raise ValueError("unexpected pending metadata file")
    labels = manifest.get("provider_coverage", [])
    if (not isinstance(labels, list)
            or not all(isinstance(label, str) and label.strip() for label in labels)
            or len(labels) != len(set(labels))):
        raise ValueError("invalid discovery provider coverage")
    return manifest


class CorpusDiscoveryWorkflow:
    """Enumerate and prepare immutable evidence without freezing a selection."""

    def __init__(
        self,
        *,
        discoverer: Callable[[DiscoveryRequest], DiscoveryBatch],
        progress: Callable[[str, Mapping[str, object]], None] | None = None,
    ) -> None:
        self.discoverer = discoverer
        self.progress = progress

    def _report(self, event: str, **details: object) -> None:
        if self.progress is not None:
            self.progress(event, details)

    @staticmethod
    def _write_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
        payload = "".join(
            json.dumps(
                sanitize_artifact_value(record),
                ensure_ascii=False,
                sort_keys=True,
            )
            + "\n"
            for record in records
        )
        atomic_write_bytes(path, payload.encode("utf-8"))

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        sanitized = sanitize_artifact_value(payload)
        atomic_write_bytes(
            path,
            (
                json.dumps(sanitized, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8"),
        )

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        with path.open("r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    @staticmethod
    def _fingerprint(spec: dict[str, Any]) -> str:
        canonical = json.dumps(
            spec,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return sha256_bytes(canonical)

    @staticmethod
    def _safe_candidate(candidate: CandidateMetadata) -> CandidateMetadata:
        payload = sanitize_artifact_value(candidate.to_dict())
        assert isinstance(payload, dict)
        return CandidateMetadata.from_dict(payload)

    @staticmethod
    def _coverage_key(item: CoverageSlice) -> tuple[str, str, int]:
        return (item.provider_id, item.venue, item.year)

    @staticmethod
    def _expected_slices(request: DiscoveryRequest) -> tuple[tuple[VenueScope, int], ...]:
        return tuple(
            (venue, year)
            for venue in request.venues
            for year in request.years
            if venue.supports_year(year)
        )

    @staticmethod
    def _covers(
        item: CoverageSlice,
        venue: VenueScope,
        year: int,
        *,
        state: str | None = None,
    ) -> bool:
        names = {name.casefold() for name in venue.all_names}
        return (
            item.year == year
            and item.venue.casefold() in names
            and (state is None or item.state == state)
        )

    @classmethod
    def _incomplete_count(
        cls,
        expected: tuple[tuple[VenueScope, int], ...],
        coverage: tuple[CoverageSlice, ...],
        diagnostics: tuple[DiscoveryDiagnostic, ...],
    ) -> int:
        if expected:
            return sum(
                not any(cls._covers(item, venue, year, state="complete") for item in coverage)
                for venue, year in expected
            )
        if diagnostics and not coverage:
            return 1
        return sum(item.state != "complete" for item in coverage)

    def run(self, spec: dict[str, Any], output: Path) -> CorpusDiscoveryResult:
        destination = output.resolve()
        destination.mkdir(parents=True, exist_ok=True)
        request_path = destination / "request-spec.json"
        manifest_path = destination / _MANIFEST_FILE
        fingerprint = self._fingerprint(spec)
        prior_manifest = _checkpoint(destination)
        if request_path.is_file():
            previous_spec = json.loads(request_path.read_text(encoding="utf-8"))
            if self._fingerprint(previous_spec) != fingerprint:
                raise ValueError("discovery output belongs to a different corpus specification")
            if prior_manifest and prior_manifest.get("request_sha256") != fingerprint:
                raise ValueError("invalid discovery request fingerprint")
        elif prior_manifest:
            raise ValueError("missing discovery request specification")
        else:
            self._write_json(request_path, spec)

        request = DiscoveryRequest.from_spec(spec)
        self._report("request_validated")
        candidates_path = destination / "candidates.jsonl"
        coverage_path = destination / "coverage.jsonl"
        diagnostics_path = destination / "discovery-errors.jsonl"
        try:
            records = self._read_jsonl(candidates_path)
            prior_candidates = tuple(CandidateMetadata.from_dict(record) for record in records)
            prior_coverage = tuple(CoverageSlice(**row) for row in self._read_jsonl(coverage_path))
            prior_diagnostics = tuple(
                DiscoveryDiagnostic(**row) for row in self._read_jsonl(diagnostics_path)
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("invalid discovery checkpoint records") from exc
        expected_slices = self._expected_slices(request)
        if prior_manifest:
            counts = {
                "candidate_count": len(records),
                "discovery_errors": len(prior_diagnostics),
                "coverage_incomplete": self._incomplete_count(
                    expected_slices, prior_coverage, prior_diagnostics
                ),
            }
            for field, decision in (("reviewable", "review_required"),
                                    ("pending_metadata", "metadata_pending"),
                                    ("hard_gate_failed", "hard_gate_failed")):
                counts[field] = sum(row.get("decision") == decision for row in records)
            if any(prior_manifest[key] != count for key, count in counts.items()):
                raise ValueError("discovery checkpoint count mismatch")
            status = _discovery_status(counts["coverage_incomplete"], counts["pending_metadata"])
            if prior_manifest.get("status") != status:
                raise ValueError("invalid discovery checkpoint status")
        del records
        prior_legacy = tuple(str(value) for value in prior_manifest.get("provider_coverage", ()))
        structured = {item.label for item in prior_coverage}
        partial: dict[str, set[str]] = {}
        for label in prior_legacy:
            provider, separator, index = label.partition(":query:")
            if separator and label not in structured:
                partial.setdefault(provider, set()).add(index)
        # Old metadata batches reported a merge error without retracting the
        # completion marker. Preserve that error as a query failure until retry.
        prior_diagnostics = tuple(
            replace(item, phase="query", retryable=True)
            if (item.phase == "merge" and item.error_code == "identity_conflict"
                and (item.provider_id in prior_legacy or item.provider_id in partial))
            else item for item in prior_diagnostics
        )
        failed_queries = {item.provider_id for item in prior_diagnostics if item.phase == "query"}
        conflict_providers = {item.provider_id for item in prior_diagnostics
                              if item.phase == "query" and item.error_code == "identity_conflict"}
        for provider, indices in partial.items():
            # A provider with partial results must still have a failed query.
            # A stale or invalid index could otherwise hide an unfinished search.
            if (provider not in failed_queries or provider in prior_legacy
                    or not indices < {str(i) for i in range(len(request.queries))}):
                raise ValueError("invalid discovery query coverage")
        retryable_providers = failed_queries | {
            item.provider_id for item in prior_diagnostics if item.retryable
        }
        # A failed enrichment is independent from an earlier successful keyword
        # search. A failed edition likewise leaves every other year's marker intact.
        invalidated = failed_queries | {
            item.provider_id for item in prior_diagnostics
            if item.retryable and item.phase not in ENRICHMENT_PHASES and item.year is None
        }
        resumable_legacy = tuple(
            label
            for label in prior_legacy
            if label not in structured and label not in invalidated
            and label.partition(":query:")[0] not in conflict_providers
        )
        # A slice warned about (e.g. possible_upstream_lag) is read again on every rerun, so
        # works the source adds later arrive and the warning goes once the slice recovers.
        recheck_keys = {
            (item.provider_id, item.venue, item.year)
            for item in prior_diagnostics
            if item.error_code in COVERAGE_WARNING_CODES and item.year is not None
        }
        recheck_labels = {f"{provider}:{venue}:{year}" for provider, venue, year in recheck_keys}
        completed_slices = frozenset(
            label
            for label in (
                *resumable_legacy,
                *(item.label for item in prior_coverage if item.state == "complete"),
            )
            if label not in recheck_labels
            # Retried enumeration may have returned previously unseen DOIs.
            and not label.endswith(ENRICHMENT_LABEL_SUFFIX)
        )
        if (
            prior_manifest.get("status") == "review_required"
            and not retryable_providers
            and not recheck_labels
            # A legacy topic-only run without a source produced an empty snapshot.
            and (request.venues or prior_candidates or
                 any(not label.endswith(ENRICHMENT_LABEL_SUFFIX) for label in prior_legacy))
        ):
            return CorpusDiscoveryResult(
                status=prior_manifest["status"], candidates_path=candidates_path,
                evidence_path=destination / "evidence-packets.jsonl", pending_metadata_path=None,
                diagnostics_path=diagnostics_path, coverage_path=coverage_path,
                request_path=request_path, manifest_path=manifest_path,
                reviewable=prior_manifest["reviewable"], pending_metadata=0,
                hard_gate_failed=prior_manifest["hard_gate_failed"],
                coverage_incomplete=prior_manifest["coverage_incomplete"],
            )
        resume_request = request.with_completed_slices(
            completed_slices
        ).with_seed_candidates(prior_candidates).with_seed_coverage(prior_coverage)
        batch = self.discoverer(resume_request)

        merged: dict[str, CandidateMetadata] = {}
        for candidate in (*prior_candidates, *batch.candidates):
            safe = self._safe_candidate(candidate)
            identity = candidate_identity(safe)
            merged[identity] = merge_candidates(merged.get(identity), safe)
        self._report("candidates_merged", candidates=len(merged))

        coverage_by_key = {
            self._coverage_key(item): item for item in prior_coverage
        }
        unfinished_rechecks: set[tuple[str, str, int]] = set()
        for item in batch.coverage:
            key = self._coverage_key(item)
            if key in recheck_keys and item.state != "complete":
                # A recheck that did not finish keeps the complete slice and its warning;
                # the next rerun checks again.
                unfinished_rechecks.add(key)
                continue
            coverage_by_key[key] = item
        coverage = tuple(
            sorted(coverage_by_key.values(), key=lambda item: self._coverage_key(item))
        )

        rerun_keys = {
            self._coverage_key(item) for item in batch.coverage
        } - unfinished_rechecks
        checked_queries = set(batch.covered_slices) | {
            item.provider_id for item in batch.diagnostics if item.phase == "query"
        }
        diagnostics = tuple(
            item
            for item in prior_diagnostics
            if (item.provider_id, item.venue, item.year) not in rerun_keys
            and (item.provider_id not in retryable_providers or (
                item.phase == "query" and item.provider_id not in checked_queries
                and item.error_code != "no_query_source"
            ))
            and item.phase not in ENRICHMENT_PHASES
        ) + tuple(
            item
            for item in batch.diagnostics
            if (item.provider_id, item.venue, item.year) not in unfinished_rechecks
        )

        real_coverage = tuple(
            item for item in coverage if item.provider_id != "discovery"
        )
        resolved_synthetic = {
            (venue.name, year)
            for venue, year in expected_slices
            if any(self._covers(item, venue, year) for item in real_coverage)
        }
        if resolved_synthetic:
            coverage = tuple(
                item
                for item in coverage
                if not (
                    item.provider_id == "discovery"
                    and (item.venue, item.year) in resolved_synthetic
                )
            )
            diagnostics = tuple(
                item
                for item in diagnostics
                if not (
                    item.provider_id == "discovery"
                    and item.error_code == "coverage_missing"
                    and (item.venue, item.year) in resolved_synthetic
                )
            )

        missing_slices = tuple(
            (venue, year)
            for venue, year in expected_slices
            if not any(self._covers(item, venue, year) for item in coverage)
        )
        if missing_slices:
            synthetic = tuple(
                CoverageSlice(
                    "discovery",
                    venue.name,
                    year,
                    "failed",
                    diagnostic_code="coverage_missing",
                )
                for venue, year in missing_slices
            )
            coverage = tuple(
                sorted(
                    (*coverage, *synthetic),
                    key=lambda item: self._coverage_key(item),
                )
            )
            diagnostics = (
                *diagnostics,
                *(
                    DiscoveryDiagnostic(
                        "discovery",
                        "coverage",
                        "coverage_missing",
                        "no provider reported the requested venue/year slice",
                        venue=venue.name,
                        year=year,
                    )
                    for venue, year in missing_slices
                ),
            )

        legacy_coverage = tuple(
            dict.fromkeys((
                *(label for label in resumable_legacy
                  if not label.endswith(ENRICHMENT_LABEL_SUFFIX)
                  and not (":query:" in label and label.partition(":query:")[0] in batch.covered_slices)),
                *batch.covered_slices,
            ))
        )
        complete_labels = tuple(
            dict.fromkeys(
                (
                    *legacy_coverage,
                    *(item.label for item in coverage if item.state == "complete"),
                )
            )
        )

        candidate_records: list[dict[str, Any]] = []
        packets: list[EvidencePacket] = []
        pending_packets: list[EvidencePacket] = []
        hard_gate_failed = 0
        for candidate in sorted(merged.values(), key=candidate_identity):
            screened = CorpusDiscoverer._screen(candidate, spec)
            prefilter = evaluate_prefilter(screened, spec)
            packet = EvidencePacket.from_candidate(
                screened,
                prefilter_signals=prefilter.signals,
            )
            if not screened.hard_gates_passed:
                decision = "hard_gate_failed"
                reasons = ("hard_gate_failed", *prefilter.exclusion_signals)
                hard_gate_failed += 1
            elif packet.metadata_state != "ready":
                decision = "metadata_pending"
                reasons = (packet.metadata_state,)
                packets.append(packet)
                pending_packets.append(packet)
            else:
                decision = "review_required"
                reasons = ("semantic_review_required",)
                packets.append(packet)
            candidate_records.append(
                {
                    **screened.to_dict(),
                    "candidate_id": packet.candidate_id,
                    "metadata_state": packet.metadata_state,
                    "prefilter_signals": prefilter.signals,
                    "exclusion_signals": prefilter.exclusion_signals,
                    "decision": decision,
                    "reasons": reasons,
                }
            )
        with _checkpoint_write(destination):
            self._write_jsonl(candidates_path, candidate_records)

            evidence_path = destination / "evidence-packets.jsonl"
            self._write_jsonl(
                evidence_path,
                (packet.to_dict() for packet in sorted(packets, key=lambda item: item.candidate_id)),
            )

            pending_path = destination / _PENDING_FILE
            pending_buffer = io.StringIO(newline="")
            pending_writer = csv.writer(pending_buffer)
            pending_writer.writerow(
                [
                    "candidate_id",
                    "title",
                    "year",
                    "venue",
                    "metadata_state",
                    "missing_fields",
                ]
            )
            for packet in sorted(pending_packets, key=lambda item: item.candidate_id):
                missing_fields = []
                if not packet.title:
                    missing_fields.append("title")
                if not packet.abstract:
                    missing_fields.append("abstract")
                pending_writer.writerow(
                    [
                        packet.candidate_id,
                        packet.title,
                        packet.year,
                        packet.venue,
                        packet.metadata_state,
                        ";".join(missing_fields),
                    ]
                )
            if pending_packets:
                atomic_write_bytes(pending_path, pending_buffer.getvalue().encode("utf-8-sig"))
            else:
                pending_path.unlink(missing_ok=True)
                pending_path = None

            self._write_jsonl(diagnostics_path, (asdict(item) for item in diagnostics))
            self._write_jsonl(coverage_path, (item.to_dict() for item in coverage))

            coverage_incomplete = self._incomplete_count(expected_slices, coverage, diagnostics)
            reviewable = sum(packet.metadata_state == "ready" for packet in packets)
            coverage_warnings = tuple(
                item for item in diagnostics if item.error_code in COVERAGE_WARNING_CODES)
            run_status = _discovery_status(coverage_incomplete, len(pending_packets))
            manifest = {
                "schema_version": 2,
                "phase": "discovery",
                "status": run_status,
                "request_sha256": fingerprint,
                "candidate_count": len(candidate_records),
                "reviewable": reviewable,
                "pending_metadata": len(pending_packets),
                "hard_gate_failed": hard_gate_failed,
                "coverage_incomplete": coverage_incomplete,
                "discovery_errors": len(diagnostics),
                "coverage_warnings": len(coverage_warnings),
                "provider_coverage": list(complete_labels),
                "request": request_path.name,
                "coverage": coverage_path.name,
                "coverage_sha256": sha256_file(coverage_path),
                "candidates": candidates_path.name,
                "candidates_sha256": sha256_file(candidates_path),
                "evidence_packets": evidence_path.name,
                "evidence_packets_sha256": sha256_file(evidence_path),
                "pending_metadata_file": pending_path.name if pending_path else None,
                "discovery_errors_file": diagnostics_path.name,
                "discovery_errors_sha256": sha256_file(diagnostics_path),
                **({"pending_metadata_sha256": sha256_file(pending_path)} if pending_path else {}),
            }
            self._write_json(manifest_path, manifest)
        self._report(
            "artifacts_written",
            candidates=len(candidate_records),
            diagnostics=len(diagnostics),
        )
        return CorpusDiscoveryResult(
            status=run_status,
            candidates_path=candidates_path,
            evidence_path=evidence_path,
            pending_metadata_path=pending_path,
            diagnostics_path=diagnostics_path,
            coverage_path=coverage_path,
            request_path=request_path,
            manifest_path=manifest_path,
            reviewable=reviewable,
            pending_metadata=len(pending_packets),
            hard_gate_failed=hard_gate_failed,
            coverage_incomplete=coverage_incomplete,
            coverage_warnings=coverage_warnings,
            needs_query_source=any(item.error_code == "no_query_source" for item in diagnostics),
        )
