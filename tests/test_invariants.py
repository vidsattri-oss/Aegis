"""Properties of telemetry, metering, capacity leases, and scoped edits."""

from contextlib import closing
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from test_workspace import DockerFixture

from aegis.contracts import CONTRACTS, paths_conflict, safe_path, scoped_plan
from aegis.engine import Lead, VerificationBlocked
from aegis.sandbox import ContainerCapacity
from aegis.store import Store


class PlanInvariants(unittest.TestCase):
    def test_explicit_verification_labels_survive_saved_plan_reuse(self):
        local = {"id": "AC1", "description": "Observe the local build."}
        external = {"id": "AC2", "description": "Observe an external service."}
        plan = {"criteria": [{**local, "description": local["description"] + " verification: observed"},
                             {**external, "description": external["description"] + " verification: target."}]}
        strict = scoped_plan(plan, verify_build=False)
        self.assertEqual(strict["criteria"], [{**local, "verification": "observed"},
                                              {**external, "verification": "target"}])
        self.assertNotIn("target_checks", strict)
        build = scoped_plan(plan, verify_build=True)
        self.assertEqual(build["criteria"], [{**local, "verification": "observed"}])
        self.assertEqual(build["target_checks"], [{**external, "status": "not_run"}])
        self.assertEqual(scoped_plan(build, verify_build=True), build)


class StoreInvariants(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(TemporaryDirectory())))
        self.project = self.store.project("Invariants", "")["id"]

    def session(self):
        return self.store.session(self.project, "Invariants", {"kind": "demo"})

    def attempt(self, sid, ident):
        self.store.write("""INSERT INTO attempts(id,session_id,stage,role,number,status,profile,started,persona,input)
                            VALUES (?,?,'qa','qa',1,'Success','{}','t','','{}')""", (ident, sid))

    def test_telemetry_cursors_partition_each_filtered_session(self):
        # A page descends through unique IDs. Using its last ID as a strict
        # upper bound excludes that entire page from the next read.
        sessions = (self.session(), self.session())
        attempts = (("first", "second", None), ("third", "fourth", None))
        for sid, row in zip(sessions, attempts):
            for attempt in row[:2]:
                self.attempt(sid, attempt)
        events = [(sessions[index], attempt) for index in range(2) for attempt in attempts[index]] * 5
        for sid, attempt in events:
            self.store.event(sid, "execution_log", {"output": "Fixture"}, attempt)

        for sid, attempt, role, limit in product(sessions, (None, "first", "fourth"), (None, "qa", "lead"), (1, 4)):
            with self.subTest(attempt=attempt, role=role, limit=limit):
                expected = [ident for ident, (owner, worker) in enumerate(events, 1)
                            if owner == sid and (attempt is None or attempt == worker)
                            and (role is None or role == ("qa" if worker else "lead"))]
                ids = []
                before = None
                while True:
                    page = self.store.telemetry(sid, attempt=attempt, role=role, before=before, limit=limit)
                    ids.extend(event["id"] for event in page["events"])
                    before = page["before"]
                    if before is None:
                        break
                self.assertEqual(ids, expected[::-1])
                for cursor in (0, len(events) // 2, len(events)):
                    delta = self.store.telemetry(sid, attempt=attempt, role=role, after=cursor, limit=limit)
                    self.assertEqual([event["id"] for event in delta["events"]],
                                     [ident for ident in expected if ident > cursor][:limit])
                    self.assertIsNone(delta["before"])

    def test_only_live_sessions_can_be_cancelled_and_only_once(self):
        for state in ("queued", "running", "completed", "failed", "cancelled", "blocked", "budget_paused"):
            with self.subTest(state=state):
                sid = self.session()
                self.store.update(sid, state=state)
                expected = state in ("queued", "running")
                self.assertEqual(self.store.cancel(sid), expected)
                self.assertFalse(self.store.cancel(sid))
                session = self.store.summary(sid)
                self.assertEqual(session["state"], state)
                self.assertEqual(bool(session["cancellation"]), expected)
                self.assertEqual(len(session["messages"]), 1 + expected)

    def test_metering_classification_conserves_total_spend(self):
        sid = self.session()
        self.attempt(sid, "metered")
        sources = ("vendor_charge", "vendor_estimate", "azure_retail", "configured_estimate", "unpriced")
        self.store.set_budget(self.project, 3)
        total = vendor = estimated = unpriced = 0
        for source, cents in product(sources, (0, 25, 100)):
            if source == "unpriced" and cents:
                continue
            with self.subTest(source=source, cents=cents):
                self.store.record_model_usage("metered", (1, 2), cents / 100, source)
                total += cents
                vendor += cents if source == "vendor_charge" else 0
                estimated += cents if source in ("vendor_estimate", "azure_retail") else 0
                unpriced += source == "unpriced"
                budget = self.store.budget(self.project)
                self.assertEqual(budget["model_cost"], total / 100)
                self.assertEqual(budget["vendor_cost"], vendor / 100)
                self.assertEqual(budget["vendor_estimate_cost"], estimated / 100)
                self.assertEqual(budget["unpriced_calls"], unpriced)
                self.assertEqual(budget["remaining_usd"], max(0, 300 - total) / 100)
                self.assertEqual(budget["reached"], total >= 300)


class CoordinationInvariants(unittest.TestCase):
    def test_conflicts_match_case_folded_component_prefixes(self):
        # A slash can occur only between safe path components. Appending a
        # slash before the prefix comparison enforces a complete component.
        alphabet = ("a", "A", "ab", "b")
        paths = ["/".join(parts) for length in range(1, 4) for parts in product(alphabet, repeat=length)]
        for left, right in product(paths, repeat=2):
            left_parts, right_parts = safe_path(left).lower().split("/"), safe_path(right).lower().split("/")
            size = min(len(left_parts), len(right_parts))
            self.assertEqual(paths_conflict(left, right), left_parts[:size] == right_parts[:size], (left, right))

    def test_capacity_ledger_conserves_nested_leases_on_success_and_error(self):
        sizes = ((0.25, 32), (0.5, 64), (1, 128))
        capacity = ContainerCapacity()
        capacity.set_engine_capacity({"cpu": 4, "ram": 1024})

        def reserve(size):
            cpu, ram = size
            return capacity.reserve([{"task": "fixture", "cpu": cpu, "ram": ram}], lambda: 1, self.fail)

        def check(leases):
            state = capacity.report()
            self.assertEqual(len(state["holds"]), len(leases))
            self.assertEqual(state["reserved"], {"cpu": sum(cpu for cpu, _ in leases),
                                                  "ram": sum(ram for _, ram in leases)})

        # Acquisition adds one held reservation under the same lock as the
        # totals. The finally block reverses those two updates on every exit.
        for outer, inner in product(sizes, repeat=2):
            with reserve(outer):
                with reserve(inner):
                    check([outer, inner])
                with self.assertRaises(InterruptedError):
                    with reserve(inner):
                        check([outer, inner])
                        raise InterruptedError("Fixture stops")
                check([outer])
            check([])

    def test_capacity_shrink_exposes_overcommit_without_admitting_another_lease(self):
        capacity = ContainerCapacity()
        capacity.set_engine_capacity({"cpu": 2, "ram": 1024})
        request = [{"task": "fixture", "cpu": 1, "ram": 64}]
        with capacity.reserve(request, lambda: 1, self.fail):
            capacity.set_engine_capacity({"cpu": 0.5, "ram": 1024})
            state = capacity.report()
            self.assertGreater(state["reserved"]["cpu"], state["budget"]["cpu"])
            with self.assertRaisesRegex(ValueError, "increase Docker capacity"):
                with capacity.reserve(request, lambda: 1, self.fail):
                    self.fail("A new lease exceeded the reduced engine budget")
        self.assertEqual(capacity.report()["reserved"], {"cpu": 0, "ram": 0})


class ReviewInvariants(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.lead = self.enterContext(closing(Lead(directory, docker=DockerFixture())))
        project = self.lead.create_project("Review invariants")
        sid = self.lead.store.session(project["id"], "Check the local planner.", {"kind": "demo", "compute_rate": 0})
        self.session = self.lead.get(sid)
        self.session["execution"] = self.lead.execution_settings()
        self.tree = self.lead.repo.checkout(self.session)
        self.criteria = [{"id": ident, "description": quote, "verification": "observed"} for ident, quote in
                         (("AC1", "Task retained after reload."), ("AC2", "Itinerary updates displayed."))]
        self.evidence = {"contract": "passed", "schema_validation": "passed", "exitCode": 0,
                         "runtime_output": {"text": "\n".join(criterion["description"] for criterion in self.criteria)}}

    def review(self, stage, verdict):
        with patch.object(self.lead, "ask", return_value={**verdict, "checks": ["Fixture"], "feedback": "Fixture result"}):
            return self.lead.review_gate(self.session, self.tree, stage, 1,
                                         {"stage": stage, "criteria": self.criteria, "evidence": self.evidence},
                                         time.monotonic() + 5, True, None)

    def test_every_required_citation_must_be_found_in_current_runner_output(self):
        quotes = [criterion["description"] for criterion in self.criteria]
        for pair in product(*[(None, "Invented result.", quote) for quote in quotes]):
            with self.subTest(pair=pair):
                citations = {criterion["id"]: quote for criterion, quote in zip(self.criteria, pair) if quote is not None}
                verdict = {"passed": True, "observations": citations}
                if list(pair) == quotes:
                    result = self.review("qa", verdict)
                    self.assertEqual(result[0]["review"]["observations"], citations)
                else:
                    with self.assertRaisesRegex(ValueError, "excerpt of observed runner output"):
                        self.review("qa", verdict)

    def test_blocked_verdicts_identify_only_unavailable_approved_criteria(self):
        for first, second, passed in product(("", "AC1"), ("", "AC2", "AC1", "AC3"), (False, True)):
            ids = [ident for ident in (first, second) if ident]
            verdict = {"passed": passed, "blocked_criteria": ids}
            legal = bool(ids) and len(ids) == len(set(ids)) and "AC3" not in ids and not passed
            with self.subTest(ids=ids, passed=passed):
                if legal:
                    with self.assertRaises(VerificationBlocked) as error:
                        self.review("development", verdict)
                    self.assertEqual(error.exception.criteria, sorted(ids))
                else:
                    with self.assertRaisesRegex(ValueError, "approved criteria that cannot run"):
                        self.review("development", verdict)

    def test_malformed_review_verdict_gets_one_schema_repair(self):
        calls = []

        def ask(_session, _role, inputs, _agent, _until, _sample):
            calls.append(inputs)
            if len(calls) == 1:
                return {"final{": "passed", "checks": ["A reviewer check."], "feedback": "A finding."}
            return {"passed": True, "checks": ["Schema repair preserved the review."], "feedback": "Accepted."}

        with patch.object(self.lead, "ask", side_effect=ask):
            result = self.lead.review_gate(self.session, self.tree, "architecture", 1,
                                           {"stage": "architecture", "criteria": [],
                                            "evidence": {"contract": "passed"}},
                                           time.monotonic() + 10, True, None)

        self.assertEqual(len(calls), 2)
        correction = calls[1]["review_correction"]
        self.assertIn("Reviewer must return a boolean verdict", correction)
        self.assertIn(CONTRACTS["review"], correction)
        self.assertTrue(result[0]["review"]["passed"])
