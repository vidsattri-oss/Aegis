import copy
import http.client
import json
import threading
import time
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

import test_workspace
from aegis import demo
from aegis.contracts import CONTRACTS, PERSONAS, validate
from aegis.engine import (ATTEMPTS, MAX_REPAIR_ROUNDS, PROVIDER_RATE_LIMIT_RETRY_DELAYS, Lead,
                          omit_unapproved_planning_urls, planning_urls, research_discovery_budget, with_model_pool)
from aegis.integrations import ProviderDeploymentError, TransientProviderError, provider_settings
from aegis.role_tools import invoke
from aegis.sandbox import ExecutionFailed, adaptive_session_limit, execution_plan, execution_policy
from aegis.usage import ProviderRateLimited


class AutonomyTest(unittest.TestCase):
    def lead(self, docker, **kwargs):
        directory = Path(self.enterContext(TemporaryDirectory()))
        return self.enterContext(closing(Lead(directory, docker=docker, **kwargs)))

    def test_planning_draft_omits_unsupplied_urls_and_marks_target_pending(self):
        references = ["Request cites https://docs.example.test/guide"]
        draft = {"stages": {
            "research": "Use https://docs.example.test/guide.",
            "qa": "Check http://localhost:8080/events.",
        }}

        cleaned, omitted = omit_unapproved_planning_urls(draft, references)

        self.assertEqual(cleaned["stages"]["research"], "Use https://docs.example.test/guide.")
        self.assertEqual(cleaned["stages"]["qa"], "Check target pending verification.")
        self.assertEqual(omitted, {"http://localhost:8080/events"})
        self.assertEqual(planning_urls(cleaned), planning_urls(references))

    def test_research_discovery_budget_reserves_final_synthesis_time(self):
        deadline = time.monotonic() + 360

        discovery_deadline, minimum_round = research_discovery_budget(deadline, 360)

        self.assertAlmostEqual(discovery_deadline, deadline - 90, delta=1)
        self.assertIn(minimum_round, (59, 60))

    def test_research_timeout_is_extended_by_default_and_honors_operator_override(self):
        timeouts = []

        def model(_settings, _key, _persona, _data, timeout):
            timeouts.append(timeout)
            return '{"summary":"Fixture"}', (1, 1)

        with patch("aegis.engine.environment", side_effect=lambda _name, default=None: default):
            lead = self.lead(test_workspace.DockerFixture(), model=model)
        self.assertEqual(lead.timeout, 240)
        self.assertEqual(lead.research_timeout, 360)
        self.assertEqual(lead.development_timeout, 360)

        project = lead.create_project("Model timeout budget")
        sid = lead.store.session(project["id"], "Verify timeout budget", provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"}))
        lead.call_model(sid, lead.get(sid)["provider"], "", "persona", {}, time.monotonic() + 300)
        self.assertGreater(timeouts[-1], 290)

        with patch("aegis.engine.environment", side_effect=lambda name, default=None:
                   "300" if name == "AEGIS_STAGE_TIMEOUT" else default):
            configured = self.lead(test_workspace.DockerFixture())
        self.assertEqual(configured.timeout, 300)
        self.assertEqual(configured.research_timeout, 300)
        self.assertEqual(configured.development_timeout, 300)

    def test_adaptive_limit_accounts_for_heavy_qa_previews_and_missing_measurements(self):
        policy = execution_policy({"adaptive_sessions": True, "sessions": 6})
        capacity = {"cpu": 8, "ram": 4096}
        plan = execution_plan(policy, capacity)
        pressure = {"budget": {"cpu": 8, "ram": 3584}, "external": {"cpu": 0, "ram": 0}, "holds": []}
        self.assertEqual(adaptive_session_limit(plan, pressure), 2)
        pressure["holds"] = [{"tasks": ["preview"], "cpu": 1, "ram": 512}]
        self.assertEqual(adaptive_session_limit(plan, pressure), 1)
        pressure["external"] = None
        self.assertEqual(adaptive_session_limit(plan, pressure), 1)
        self.assertEqual(adaptive_session_limit({**plan, "adaptive_sessions": False}, pressure), 6)

    def test_scheduler_admits_more_work_when_pressure_recovers(self):
        class Docker(test_workspace.DockerFixture):
            busy = True

            def engine_capacity(self):
                return {"cpu": 8, "ram": 4096}

            def external_usage(self, workspace):
                return {"cpu": 4, "ram": 2304} if self.busy else {"cpu": 0, "ram": 0}

        docker = Docker()
        lead = self.lead(docker)
        lead.configure_execution({"adaptive_sessions": True, "sessions": 3})
        first, second = (lead.create_project(name)["id"] for name in ("First", "Second"))
        running = {project: threading.Event() for project in (first, second)}
        finish = threading.Event()

        def run(session):
            running[session["project_id"]].set()
            if not finish.wait(20):
                raise TimeoutError("Test did not release the session")
            lead.store.update(session["id"], state="completed")

        with patch.object(lead, "_run", side_effect=run):
            try:
                first_lap = lead.launch(first, "", sample=True)
                self.assertTrue(running[first].wait(3))
                second_lap = lead.launch(second, "", sample=True)
                self.assertEqual(lead.get(second_lap)["state"], "queued")
                self.assertFalse(running[second].is_set())
                docker.busy = False
                self.assertTrue(running[second].wait(12))
                self.assertEqual(lead.execution_settings()["effective_sessions"], 2)
            finally:
                finish.set()
            for sid in (first_lap, second_lap):
                self.assertEqual(test_workspace.WorkspaceTest.completed(lead, sid)["state"], "completed")

    def test_model_slots_limit_requests_and_release_the_slot_after_failure(self):
        first_active = threading.Event()
        second_active = threading.Event()
        release = threading.Event()

        def model(settings, key, persona, data, timeout):
            if data == "first":
                first_active.set()
                if not release.wait(10):
                    raise TimeoutError("Fixture did not release the model call")
                raise RuntimeError("Provider disconnected")
            second_active.set()
            return "OK", (0, 0)

        lead = self.lead(test_workspace.DockerFixture(), model=model)
        lead.configure_execution({"model_slots": 1})
        with ThreadPoolExecutor(max_workers=2) as workers:
            deadline = time.monotonic() + 12
            first = workers.submit(lead.call_model, None, {}, "", "", "first", deadline)
            try:
                self.assertTrue(first_active.wait(3))
                second = workers.submit(lead.call_model, None, {}, "", "", "second", deadline)
                self.assertFalse(second_active.wait(0.4))
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "Provider disconnected"):
                first.result(timeout=3)
            self.assertEqual(second.result(timeout=3), ("OK", (0, 0)))
        self.assertEqual(lead.active_model_calls, 0)

    def test_provider_rate_limit_delays_requests_for_the_same_endpoint(self):
        calls = []
        endpoint = "http://127.0.0.1:8181/v1"

        def model(settings, key, persona, data, timeout):
            calls.append((settings["endpoint"], time.monotonic()))
            if len(calls) == 1:
                raise ProviderRateLimited(0.5)
            return "OK", (0, 0)

        lead = self.lead(test_workspace.DockerFixture(), model=model)
        settings = provider_settings({"kind": "local", "endpoint": endpoint, "model": "fixture"})
        with self.assertRaises(ProviderRateLimited):
            lead._call_model(None, settings, "", "", {}, time.monotonic() + 3)
        retry_at = lead.provider_retry_at[endpoint]
        alternate = {**settings, "model": "another-deployment"}
        with self.assertRaises(ProviderRateLimited):
            lead._call_model(None, alternate, "", "", {}, time.monotonic() + 0.05)
        self.assertEqual(len(calls), 1)
        separate = {**settings, "endpoint": "http://127.0.0.1:8282/v1"}
        lead.call_model(None, separate, "", "", {}, time.monotonic() + 3)
        self.assertEqual(lead.call_model(None, alternate, "", "", {}, time.monotonic() + 3)[0], "OK")
        self.assertGreaterEqual(calls[-1][1], retry_at)

    def test_rate_limit_retries_three_times_with_incremental_delays(self):
        lead = self.lead(test_workspace.DockerFixture())
        settings = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        project = lead.create_project("Rate limit retries")
        sid = lead.store.session(project["id"], "Retry a rate limited call", settings)
        self.assertEqual(PROVIDER_RATE_LIMIT_RETRY_DELAYS, (1, 3, 60))

        with patch.object(lead, "_call_model", side_effect=[ProviderRateLimited(0.01) for _ in range(4)]) as call, \
                patch.object(lead.store, "event", wraps=lead.store.event) as event:
            with self.assertRaises(ProviderRateLimited):
                lead.call_model(sid, settings, "", "", {}, time.monotonic() + 120)

        self.assertEqual(call.call_count, 4)
        backoffs = [item.args[2] for item in event.call_args_list if item.args[1] == "provider_backoff"]
        self.assertEqual([item["retry"] for item in backoffs], [1, 2, 3])
        self.assertEqual([item["wait_seconds"] for item in backoffs], [1, 3, 60])
        self.assertEqual(lead.active_model_calls, 0)

    def test_autoresearch_rejects_fabricated_quotes_and_follows_the_remaining_gap(self):
        urls = ["https://docs.python.org/input", "https://docs.python.org/storage"]
        excerpts = ["The app checks keyboard input in an event handler.", "SQLite writes should happen in a transaction."]
        quotes = dict(zip(urls, excerpts, strict=True))
        observed = []
        final_citations = [urls[0], "https://docs.python.org/unverified"]

        def source(url, hosts, timeout, topic):
            return {"url": url, "excerpt": quotes[url]}

        def proof(criterion, index, quote=None):
            return {"criterion": criterion, "url": urls[index], "quote": quote or excerpts[index],
                    "reason": "This directly informs how to implement the criterion."}

        def ask(session, role, data, agent, until, sample, instruction=None):
            if "round" not in data:
                self.assertIn("source_index.sources", instruction)
                self.assertIn("Required output: " + CONTRACTS["research"], instruction)
                return {"summary": "Input and storage research", "findings": excerpts,
                        "decisions": ["Use transactions"],
                        "sources": list(final_citations)}
            observed.append(list(data["gaps"]))
            return {
                1: {"urls": [urls[0]], "support": [proof("AC1", 0)]},
                2: {"urls": [urls[0], urls[1]], "support": [proof("AC1", 0), proof("AC2", 0, "This quote was invented and cannot be verified")]},
                3: {"done": True, "support": [proof("AC2", 1)]},
            }[data["round"]]

        lead = self.lead(test_workspace.DockerFixture(), fetch=source)
        project = lead.create_project("Research fixture")
        sid = lead.store.session(project["id"], "Build a task board", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = execution_plan(execution_policy({"deep_research": True}), None)
        criteria = [{"id": "AC1", "description": "Keyboard use"}, {"id": "AC2", "description": "Durable state"}]
        data = {"request": session["prompt"], "approved": {"lead": {"criteria": criteria}}}
        deadline = time.monotonic() + 15
        with lead.agent(session, "research", "research", 0, {"stage": "research"}, deadline) as prior_agent:
            lead.store.event(sid, "tool_result", {"tool": "research.fetch", "url": urls[0],
                                                   "excerpt": excerpts[0]}, prior_agent["id"])
        with patch.object(lead, "ask", side_effect=ask):
            with lead.agent(session, "research", "research", 1, data, deadline) as agent:
                result = lead.research(session, data, agent, deadline, False)
        self.assertEqual(observed, [["AC1", "AC2"], ["AC2"], ["AC2"]])
        self.assertEqual(result["research_coverage"], {"supported": [proof("AC1", 0), proof("AC2", 1)], "gaps": []})
        self.assertEqual(result["sources"], urls)
        self.assertTrue(any(event["payload"].get("removed_count") == 1
                            for event in lead.store.rows("SELECT payload FROM events WHERE kind='research_citations_filtered'")))
        rounds = lead.store.rows("SELECT payload FROM events WHERE kind='research_round' ORDER BY id")
        self.assertEqual([row["payload"]["remaining_criteria"] for row in rounds], [["AC2"], ["AC2"], []])
        final_citations[:] = ["https://docs.python.org/unverified"]
        with self.assertRaisesRegex(ValueError, "cite at least one source verified by the Lead"):
            with patch.object(lead, "ask", side_effect=ask):
                with lead.agent(session, "research", "research", 2, data, deadline) as agent:
                    lead.research(session, data, agent, deadline, False)

    def test_research_cites_bounded_project_files_when_assignment_restricts_sources(self):
        def no_fetch(*_):
            raise AssertionError("Project-only research must not fetch external sources")

        lead = self.lead(test_workspace.DockerFixture(), fetch=no_fetch)
        project = lead.create_project("Project source research")
        sid = lead.store.session(project["id"], "Inspect the existing backend", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = execution_plan(execution_policy({}), None)
        files = {"server.py": "ROUTES = ['/api/assets', '/api/vote']\n", "app.js": "fetch('/api/assets')\n",
                 "README.md": "Run with python server.py\n"}
        assignment = "Inspect server.py and app.js. Cite only verified project files."
        data = lead.context(session, "research", {"lead": {"criteria": []}}, files, None, [], assignment=assignment)
        source_id = "file://project/server.py"

        def ask(_session, role, inputs, _agent, _until, _sample, instruction=None):
            if "round" in inputs:
                self.assertIn(source_id, [source["url"] for source in inputs["evidence"]])
                self.assertIn("do not request external URLs", instruction)
                return {"urls": [], "packages": [], "done": True}
            return {"summary": "The backend exposes asset and vote routes.",
                    "findings": ["server.py defines both API routes."], "sources": [source_id],
                    "decisions": ["Use the existing route names."]}

        deadline = time.monotonic() + 15
        with patch.object(lead, "ask", side_effect=ask):
            with lead.agent(session, "research", "research", 1, data, deadline) as agent:
                result = lead.research(session, data, agent, deadline, False)

        self.assertEqual(result["sources"], [source_id])
        self.assertEqual(result["evidence"][0]["path"], "server.py")

    def test_lead_prompt_compiles_concrete_specs_without_forcing_extreme_targets(self):
        lead = self.lead(test_workspace.DockerFixture())
        project = lead.create_project("Lead prompt fixture")
        sid = lead.store.session(project["id"], "Improve the app's responsiveness", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = execution_plan(execution_policy({}), None)
        data = {"request": session["prompt"], "stage": "lead", "approved": {}}

        with lead.agent(session, "lead", "lead", 1, data, time.monotonic() + 15) as agent:
            persona = agent["persona"]

        self.assertIn("Compiled Spec of 3–5 bullets", persona)
        self.assertIn("perceived latency or progressive disclosure", persona)
        self.assertIn("Do not invent fixed 10× targets", persona)
        self.assertIn("avoid checks that pass vacuously", persona)
        self.assertIn("ablation as a separately scoped evaluation", persona)

    def test_qa_repairs_invalid_actions_and_keeps_navigation_local(self):
        lead = self.lead(test_workspace.DockerFixture())
        project = lead.create_project("QA path fixture")
        sid = lead.store.session(project["id"], "Verify a local page", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = execution_plan(execution_policy({}), None)
        criteria = [{"id": "AC1", "description": "The page title is shown"}]
        data = {"request": session["prompt"], "stage": "qa", "approved": {"lead": {"criteria": criteria}}}
        invalid = {"summary": "Initial QA plan", "checks": [{"criterion": "AC1", "evidence": "Read the title."}],
                   "journeys": [{"name": "Load page", "steps": [
                       {"action": "goto", "path": "http://127.0.0.1:8080/"},
                       {"action": "textContains", "selector": "title", "value": "AI Asset Studio"},
                   ]}]}
        corrected = {"summary": "Supported QA plan", "checks": invalid["checks"],
                     "journeys": [{"name": "Load page", "steps": [
                         {"action": "goto", "path": "/"},
                         {"action": "text", "selector": "title", "value": "AI Asset Studio"},
                     ]}]}
        calls = []

        def ask(_session, _role, inputs, _agent, _until, _sample, instruction=None):
            calls.append(inputs)
            return invalid if len(calls) == 1 else corrected

        with patch.object(lead, "ask", side_effect=ask):
            with lead.agent(session, "qa", "qa", 1, data, time.monotonic() + 15) as agent:
                self.assertIn("runner starts the app and supplies its origin", agent["persona"])
                result, _ = lead.produce(session, "qa", data, {"lead": {"criteria": criteria}}, agent,
                                         time.monotonic() + 15, False)

        self.assertEqual(len(calls), 2)
        self.assertIn("Unsupported browser action", calls[1]["tool_feedback"]["result"]["error"])
        self.assertEqual(result["journeys"][0]["steps"][0]["path"], "/")
        self.assertEqual(invalid["journeys"][0]["steps"][0]["path"], "http://127.0.0.1:8080/")
        external = {**corrected, "journeys": [{"name": "External", "steps": [
            {"action": "goto", "path": "https://example.com/"},
            {"action": "visible", "selector": "h1"},
        ]}]}
        with self.assertRaisesRegex(ValueError, "Browser paths must be local"):
            validate("qa", lead.normalize_qa_paths(external))

    def test_qa_controller_adds_fps_measurement_for_explicit_performance_criteria(self):
        draft = {"summary": "Check the leaderboard", "checks": [{"criterion": "AC4", "evidence": "Measure browser FPS."}],
                 "journeys": [{"name": "Load board", "steps": [
                     {"action": "goto", "path": "/"},
                     {"action": "visible", "selector": "canvas#leaderboard"},
                 ]}]}
        criteria = [{"id": "AC4", "description": "The leaderboard maintains FPS >= 10 during initial draw."}]
        normalized, injected = Lead.instrument_qa_fps(draft, criteria, {"index.html": ""})
        self.assertEqual(draft["journeys"][0]["steps"], [
            {"action": "goto", "path": "/"}, {"action": "visible", "selector": "canvas#leaderboard"},
        ])
        self.assertEqual(normalized["journeys"][0]["steps"][-1], {
            "action": "fps", "selector": "canvas#leaderboard", "minimum_fps": 10.0,
            "duration_ms": 1000, "criteria": ["AC4"],
        })
        self.assertEqual(injected, [{"criteria": ["AC4"], "selector": "canvas#leaderboard", "minimum_fps": 10.0}])
        validate("qa", normalized)
        again, extra = Lead.instrument_qa_fps(normalized, criteria, {"index.html": ""})
        self.assertEqual(extra, [])
        self.assertEqual(again["journeys"][0]["steps"].count(normalized["journeys"][0]["steps"][-1]), 1)

    def test_qa_controller_leaves_non_fps_criteria_unchanged(self):
        draft = copy.deepcopy(demo.EXAMPLES["qa"])
        normalized, injected = Lead.instrument_qa_fps(
            draft, [{"id": "AC1", "description": "The app returns HTTP 200."}], demo.FILES)
        self.assertEqual(normalized, draft)
        self.assertEqual(injected, [])

    def test_qa_controller_asserts_required_json_content_type_and_updates_stale_evidence(self):
        draft = {"summary": "Check the API", "checks": [{"criterion": "AC2", "evidence":
                 "The browser actions do not expose response headers, so Content-Type remains unverified."}],
                 "journeys": [{"name": "Load assets", "steps": [
                     {"action": "goto", "path": "/api/assets"},
                     {"action": "text", "selector": "body", "value": "asset"},
                 ]}]}
        criteria = [{"id": "AC2", "description":
                     "GET /api/assets returns a JSON array with the correct Content-Type."}]
        normalized, changes = Lead.instrument_qa_content_type(draft, criteria)
        self.assertNotIn("expect_content_type", draft["journeys"][0]["steps"][0])
        self.assertEqual(normalized["journeys"][0]["steps"][0]["expect_content_type"], "application/json")
        self.assertIn("content_type", normalized["checks"][0]["evidence"])
        self.assertEqual(changes, [{"criterion": "AC2", "path": "/api/assets", "content_type": "application/json"}])
        validate("qa", normalized)

    def test_qa_controller_instruments_vote_task_ranking_and_network_evidence(self):
        draft = {"summary": "Check runtime outcomes", "checks": [
            {"criterion": "AC3", "evidence": "The returned object is not captured."},
            {"criterion": "AC6", "evidence": "The source does not expose shell or eval checks."},
            {"criterion": "AC7", "evidence": "Ranking changes are not checked."},
            {"criterion": "AC8", "evidence": "External requests are not captured."},
        ], "journeys": [{"name": "Vote on Pioneer", "steps": [
            {"action": "goto", "path": "/"},
            {"action": "visible", "selector": ".rank-open[data-asset-id=\"pioneer\"]"},
            {"action": "text", "selector": "#statusMessage", "value": "10 assets loaded."},
            {"action": "click", "selector": ".rank-open[data-asset-id=\"pioneer\"]"},
            {"action": "click", "selector": "#upvote"},
            {"action": "text", "selector": "#assetScore", "value": "11"},
        ]}]}
        criteria = [
            {"id": "AC3", "description": "POST /api/vote returns the updated asset object."},
            {"id": "AC6", "description": "POST /api/task returns a result without shell execution or eval."},
            {"id": "AC7", "description": "Observe updated leaderboard rankings without reload."},
            {"id": "AC8", "description": "No external network dependencies are fetched at runtime."},
        ]
        files = {"server.py": "_FIXTURE = [('pioneer', 'Pioneer', 10), ('atlas', 'Atlas', 9), "
                               "('cognix', 'Cognix', 12)]\n"}
        normalized, changes = Lead.instrument_qa_observability(draft, criteria, files)
        self.assertEqual(normalized["journeys"][0]["steps"][5], {
            "action": "text", "selector": "#statusMessage",
            "value": "Pioneer score 11, rank 2; kept the same rank.",
        })
        self.assertEqual(normalized["journeys"][0]["steps"][2]["value"], "10 assets loaded.")
        self.assertTrue(all(any(marker in check["evidence"].casefold() for marker in
                             ("browser api response", "same-page", "safety audit", "network audit"))
                            for check in normalized["checks"]))
        self.assertEqual({item["criterion"] for item in changes}, {"AC3", "AC6", "AC7", "AC8"})
        validate("qa", normalized)

    def test_second_qa_repair_resumes_from_its_checkpoint_with_the_same_test_plan(self):
        class Docker(test_workspace.DockerFixture):
            def __init__(self):
                super().__init__()
                self.qa_inputs = []

            def execute(self, name, workspace, role, source, checks, timeout, log, *, resources=None):
                if role == "qa":
                    self.qa_inputs.append((checks / "journeys.json").read_bytes())
                    page = (source / "index.html").read_text(encoding="utf-8")
                    if "<!-- Focus fixed -->" not in page:
                        raise ExecutionFailed("Keyboard focus did not return after closing the panel")
                    if "<!-- State fixed -->" not in page:
                        raise ExecutionFailed("The task status did not persist after reload")
                return super().execute(name, workspace, role, source, checks, timeout, log, resources=resources)

        docker = Docker()
        lead = self.lead(docker)
        project = lead.create_project("QA repair fixture")
        ask = lead.ask

        def model(session, role, data, agent, until, sample, **options):
            if role == "development" and "repair" in data:
                repair = data["repair"]
                draft = copy.deepcopy(repair["candidate"])
                if repair["round"] == 1:
                    self.assertIn("Keyboard focus", repair["failure"])
                    self.assertEqual(repair["prior_failures"], [])
                    draft["files"]["index.html"] += "\n<!-- Focus fixed -->\n"
                else:
                    self.assertEqual(repair["round"], 2)
                    self.assertIn("The task status did not persist", repair["failure"])
                    self.assertIn("Keyboard focus", repair["prior_failures"][0])
                    self.assertIn("<!-- Focus fixed -->", draft["files"]["index.html"])
                    draft["files"]["index.html"] += "\n<!-- State fixed -->\n"
                return draft
            return ask(session, role, data, agent, until, sample, **options)

        run_stage = lead.run_stage

        def interrupt(session, tree, stage, *args):
            if stage == "development" and len(session.get("repair", {}).get("history", [])) == 2:
                raise RuntimeError("Interrupted after repair checkpoint")
            return run_stage(session, tree, stage, *args)

        with patch.object(lead, "ask", side_effect=model):
            with patch.object(lead, "run_stage", side_effect=interrupt):
                sid = lead.launch(project["id"], "", sample=True)
                first = test_workspace.WorkspaceTest.completed(lead, sid)
            self.assertEqual(first["state"], "failed")
            self.assertIn("repair checkpoint", first["error"])
            lead.retry(sid)
            result = test_workspace.WorkspaceTest.completed(lead, sid)
        self.assertEqual(result["state"], "completed", result["error"])
        self.assertEqual(docker.qa_inputs, [docker.qa_inputs[0]] * 3)
        self.assertEqual(len([agent for agent in result["agents"] if agent["role"] == "development"]), 3)
        self.assertIn("<!-- State fixed -->", (lead.repo.root / f"projects/{project['id']}/app/index.html").read_text())
        self.assertEqual([gate["details"]["repair_round"] for gate in result["gates"]
                          if gate["stage"] in ("development", "qa")], [2, 2])
        events = lead.store.rows("SELECT payload FROM events WHERE kind='repair_requested' ORDER BY id")
        self.assertEqual([event["payload"]["round"] for event in events], [1, 2])

    def test_qa_review_requests_revision_only_with_an_observed_source_defect(self):
        class Docker(test_workspace.DockerFixture):
            def execute(self, name, workspace, role, source, checks, timeout, log, *, resources=None):
                if role == "qa" and "<!-- Corrected -->" not in (source / "index.html").read_text():
                    log("Task count after reload was 0 of 2")
                return super().execute(name, workspace, role, source, checks, timeout, log, resources=resources)

        docker = Docker()
        lead = self.lead(docker)
        project = lead.create_project("Evidence-driven revision fixture")
        ask = lead.ask
        reviews = []

        def model(session, role, data, agent, until, sample, **options):
            if role == "development" and (repair := data.get("repair")):
                self.assertIn("AC1: Persist the task count", repair["failure"])
                self.assertIn("Task count after reload was 0 of 2", repair["failure"])
                draft = copy.deepcopy(repair["candidate"])
                draft["files"]["index.html"] += "\n<!-- Corrected -->\n"
                return draft
            if role == "review" and data["stage"] == "qa":
                output = data["evidence"]["runtime_output"]["text"]
                reviews.append(output)
                if "Task count" in output:
                    excerpt = "Task count after reload was 0 of 3" if len(reviews) == 1 else "Task count after reload was 0 of 2"
                    return {"passed": False, "checks": ["Reviewed observed task count"], "feedback": "Persist the task count.",
                            "source_defect": {"criterion": "AC1", "excerpt": excerpt}}
            return ask(session, role, data, agent, until, sample, **options)

        with patch.object(lead, "ask", side_effect=model):
            sid = lead.launch(project["id"], "", sample=True)
            result = test_workspace.WorkspaceTest.completed(lead, sid)
        self.assertEqual(result["state"], "completed", result["error"])
        self.assertEqual(docker.executions, ["deploy", "qa", "qa", "deploy", "qa", "deploy"])
        events = lead.store.rows("SELECT payload FROM events WHERE kind='repair_requested'")
        self.assertEqual(len(events), 1)
        self.assertNotIn("0 of 3", events[0]["payload"]["message"])

    def test_repair_stops_on_repeated_snapshots_or_persistent_qa_failure(self):
        class Docker(test_workspace.DockerFixture):
            def execute(self, name, workspace, role, source, checks, timeout, log, *, resources=None):
                if role == "qa":
                    self.executions.append(role)
                    raise ExecutionFailed("The approved journey keeps failing")
                return super().execute(name, workspace, role, source, checks, timeout, log, resources=resources)

        for repeated in (True, False):
            with self.subTest(repeated=repeated):
                docker = Docker()
                lead = self.lead(docker)
                project = lead.create_project("Repair limits fixture")
                ask = lead.ask
                rounds = []

                def model(session, role, data, agent, until, sample, **options):
                    if role == "development" and (repair := data.get("repair")):
                        rounds.append(repair["round"])
                        draft = copy.deepcopy(repair["candidate"])
                        if not repeated:
                            draft["files"]["index.html"] += f"\n<!-- Revision {repair['round']} -->\n"
                        return draft
                    return ask(session, role, data, agent, until, sample, **options)

                with patch.object(lead, "ask", side_effect=model):
                    sid = lead.launch(project["id"], "", sample=True)
                    result = test_workspace.WorkspaceTest.completed(lead, sid)
                    self.assertEqual(result["state"], "failed")
                    self.assertIsNone(result["bundle"])
                    if repeated:
                        self.assertEqual(rounds, [1] * ATTEMPTS)
                        self.assertIn("source snapshot that already failed", result["error"])
                        self.assertEqual(docker.executions, ["deploy", "qa"])
                    else:
                        self.assertEqual(rounds, list(range(1, MAX_REPAIR_ROUNDS + 1)))
                        self.assertIn(f"after {MAX_REPAIR_ROUNDS} automatic repair rounds", result["error"])
                        self.assertEqual(docker.executions, ["deploy", "qa"] * (MAX_REPAIR_ROUNDS + 1))
                        lead.retry(sid)
                        retried = test_workspace.WorkspaceTest.completed(lead, sid)
                        self.assertEqual((retried["state"], retried["error"]), ("failed", result["error"]))
                        self.assertEqual(docker.executions[-2:], ["qa", "qa"])
                        self.assertEqual(rounds, list(range(1, MAX_REPAIR_ROUNDS + 1)))

    def test_qa_review_uses_the_same_scope_and_operator_notes_as_the_qa_agent(self):
        docker = test_workspace.DockerFixture()
        lead = self.lead(docker)
        project = lead.create_project("QA scope fixture")
        sid = lead.store.session(project["id"], "Check the local board and measure its hosted load time.",
                                 provider_settings({"kind": "demo"}))
        lead.store.update(sid, state="running", stage="qa")
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        plan = copy.deepcopy(demo.EXAMPLES["lead"])
        plan["stages"]["qa"] = "Verify the local board and measure the hosted page."
        plan["crew_notes"] = {"qa": "Measure the actual hosted page when it is available."}
        plan["criteria"] = plan["criteria"][:1]
        qa_plan = copy.deepcopy(demo.EXAMPLES["qa"])
        qa_plan["checks"] = qa_plan["checks"][:1]
        note = "Verify the local board now. Defer hosted verification until the page is available and report it as not run."
        qa_notes = []

        def model(session, role, data, agent, until, sample, **options):
            notes = data.get("operator_notes", [])
            self.assertIn("mark them as not run", agent["persona"])
            self.assertIn("still need observed execution evidence", agent["persona"])
            if role == "qa":
                qa_notes.append(notes)
                return qa_plan
            self.assertEqual(role, "review")
            self.assertEqual(notes, qa_notes[-1])
            self.assertEqual(data["assignment"], plan["stages"]["qa"])
            self.assertEqual(data["lead_guidance"], plan["crew_notes"]["qa"])
            self.assertEqual(data["criteria"], plan["criteria"])
            self.assertEqual(data["evidence"]["exitCode"], 0)
            if not notes:
                lead.chat(sid, note, handoff=True)
                return {"passed": False, "checks": ["Hosted scope unclear"], "feedback": "Clarify the hosted scope."}
            self.assertEqual(notes, [note])
            return {"passed": True, "checks": ["Local board verified", "Hosted check not run"], "feedback": "Local QA complete."}

        approved = {"lead": plan, "development": demo.EXAMPLES["development"]}
        with patch.object(lead, "ask_model", side_effect=model):
            lead.run_stage(session, lead.repo.checkout(session), "qa", approved, {}, True, None)

        self.assertEqual(qa_notes, [[], [note]])
        self.assertEqual(docker.executions, ["qa", "qa"])
        gate = lead.store.row("SELECT state,details FROM gates WHERE session_id=? AND stage='qa'", (sid,))
        self.assertEqual(gate["state"], "passed")
        self.assertEqual(gate["details"]["attempt"], 2)
        self.assertIn("Hosted check not run", gate["details"]["review"]["checks"])


    def test_required_target_verification_blocks_before_development(self):
        docker = test_workspace.DockerFixture()
        lead = self.lead(docker)
        project = lead.create_project("Target verification fixture")
        plan = copy.deepcopy(demo.EXAMPLES["lead"])
        plan["criteria"][0]["verification"] = "target"

        with patch.dict(demo.EXAMPLES, {"lead": plan}):
            sid = lead.launch(project["id"], "", sample=True)
            result = test_workspace.WorkspaceTest.completed(lead, sid)

        self.assertEqual((result["state"], result["stage"]), ("blocked", "development"))
        gate = result["gates"][-1]
        self.assertEqual(gate["state"], "blocked")
        self.assertEqual(gate["details"]["checks"], [{"criterion": "AC1", "status": "blocked"}])
        self.assertFalse(any(agent["role"] == "development" for agent in result["agents"]))
        self.assertEqual(docker.executions, [])
        with self.assertRaisesRegex(ValueError, "Start a build-verification session"):
            lead.retry(sid)
        self.assertEqual(lead.get(sid)["state"], "blocked")

    def test_build_scope_retries_blocked_qa_and_keeps_target_checks_pending(self):
        docker = test_workspace.DockerFixture()
        lead = self.lead(docker)
        project = lead.create_project("Build verification fixture")
        plan = copy.deepcopy(demo.EXAMPLES["lead"])
        target = {"id": "AC5", "description": "Observe the planner on an existing hosted deployment."}
        required = list(plan["criteria"])
        plan["criteria"].append({**target, "description": target["description"] + " verification: target"})
        plan["target_checks"] = [{**target, "status": "passed"}]
        plan["specialists"] = [{"name": "Hosted check", "persona": "Review deployment readiness.",
                                "assignment": "Verify the separate hosted deployment.", "stage": "qa", "criterion": "AC5",
                                "paths": [], "deliverable": "One observed hosted result."}]
        pending = [{**target, "status": "not_run"}]
        ask = lead.ask_model
        ready = False

        def model(session, role, data, agent, until, sample, **options):
            if role == "review" and data["stage"] in ("development", "qa", "deploy"):
                self.assertEqual(data["verification_scope"], "build")
                self.assertEqual(data["criteria"], required)
                self.assertEqual(data["target_checks"], pending)
            if role == "review" and data["stage"] == "qa" and not ready:
                return {"passed": False, "blocked_criteria": ["AC1"], "checks": ["Local prerequisite missing"],
                        "feedback": "Keyboard interaction evidence is unavailable."}
            return ask(session, role, data, agent, until, sample, **options)

        with patch.dict(demo.EXAMPLES, {"lead": plan}), patch.object(lead, "ask_model", side_effect=model):
            sid = lead.launch(project["id"], "", sample=True, verify_build=True)
            blocked = test_workspace.WorkspaceTest.completed(lead, sid)
            self.assertEqual((blocked["state"], blocked["stage"]), ("blocked", "qa"))
            self.assertEqual(blocked["plan"]["target_checks"], pending)
            self.assertEqual(docker.executions, ["deploy", "qa"])

            ready = True
            lead.retry(sid)
            result = test_workspace.WorkspaceTest.completed(lead, sid)

        self.assertEqual(result["state"], "completed", result["error"])
        self.assertTrue(result["verify_build"])
        self.assertEqual(result["plan"]["target_checks"], pending)
        self.assertFalse(any(agent["role"] == "specialist" for agent in result["agents"]))
        self.assertIn("External checks remain not run.", result["messages"][-1]["text"])
        self.assertEqual(result["id"], blocked["id"])
        self.assertEqual({gate["stage"]: gate["commit_sha"] for gate in blocked["gates"] if gate["state"] == "passed"},
                         {gate["stage"]: gate["commit_sha"] for gate in result["gates"] if gate["stage"] not in ("qa", "deploy")})
        self.assertEqual(docker.executions, ["deploy", "qa", "qa", "deploy"])
        with ZipFile(result["bundle"]) as archive:
            self.assertEqual(json.loads(archive.read(".omni-build.json"))["verification"],
                             {"scope": "build", "target_checks": pending})

    def test_build_review_reassesses_a_block_based_on_pending_testing(self):
        docker = test_workspace.DockerFixture()
        lead = self.lead(docker)
        project = lead.create_project("Pending testing fixture")
        ask = lead.ask_model
        reviews = []

        def model(session, role, data, agent, until, sample, **options):
            if role == "review" and data["stage"] == "development":
                self.assertEqual(data["evidence"]["exitCode"], 0)
                self.assertEqual(data["testing_status"], "pending")
                self.assertIn("Testing will run the local acceptance checks", agent["persona"])
                reviews.append(data.get("review_correction"))
                if len(reviews) == 1:
                    return {"passed": False, "blocked_criteria": ["AC1"], "checks": ["No browser results"],
                            "feedback": "Browser acceptance results were not observed."}
                self.assertIn("The sandbox build finished successfully", reviews[-1])
            if role == "review" and data["stage"] == "qa":
                self.assertNotIn("testing_status", data)
                self.assertEqual(data["evidence"]["exitCode"], 0)
            return ask(session, role, data, agent, until, sample, **options)

        with patch.object(lead, "ask_model", side_effect=model):
            sid = lead.launch(project["id"], "", sample=True, verify_build=True)
            result = test_workspace.WorkspaceTest.completed(lead, sid)

        self.assertEqual(result["state"], "completed", result["error"])
        self.assertEqual(len(reviews), 2)
        self.assertEqual(docker.executions, ["deploy", "qa", "deploy"])
        self.assertEqual([agent["number"] for agent in result["agents"]
                          if agent["stage"] == "development" and agent["role"] == "development"], [1])

    def test_development_reviewer_blocks_a_legacy_plan_with_an_unavailable_prerequisite(self):
        docker = test_workspace.DockerFixture()
        lead = self.lead(docker)
        project = lead.create_project("Missing prerequisite fixture")
        ask = lead.ask_model

        def model(session, role, data, agent, until, sample, **options):
            if role == "review" and data["stage"] == "development":
                return {"passed": False, "blocked_criteria": ["AC1"], "checks": ["External dependency unavailable"],
                        "feedback": "AC1 requires an environment outside the submitted build."}
            return ask(session, role, data, agent, until, sample, **options)

        with patch.object(lead, "ask_model", side_effect=model):
            sid = lead.launch(project["id"], "", sample=True)
            result = test_workspace.WorkspaceTest.completed(lead, sid)

        self.assertEqual((result["state"], result["stage"]), ("blocked", "development"))
        self.assertEqual(result["gates"][-1]["details"]["checks"], [{"criterion": "AC1", "status": "blocked"}])
        attempts = [agent for agent in result["agents"] if agent["stage"] == "development"]
        self.assertEqual([(agent["role"], agent["status"]) for agent in attempts],
                         [("development", "Success"), ("review", "Blocked")])
        self.assertEqual(docker.executions, ["deploy"])

    def test_planning_reviewer_reassesses_a_request_for_future_execution(self):
        docker = test_workspace.DockerFixture()
        lead = self.lead(docker)
        project = lead.create_project("Stage review fixture")
        ask = lead.ask_model
        decisions = []

        def model(session, role, data, agent, until, sample, **options):
            if role == "review" and data["stage"] == "lead":
                self.assertIn("Review the plan", data["review_scope"])
                self.assertIn("Source is a Development deliverable", agent["persona"])
                self.assertNotIn("exitCode", data["evidence"])
                for receipt in (data["evidence"], data["verified_evidence"]):
                    self.assertNotIn("contract", receipt)
                    self.assertEqual(receipt["schema_validation"], "passed")
                    self.assertEqual(receipt["execution"], "not run")
                decisions.append(data.get("review_correction"))
                if len(decisions) == 1:
                    return {"passed": False, "checks": ["Execution results absent"], "feedback": "Show implemented source.",
                            "rejection_basis": "future_stage"}
                self.assertIn("current stage", data["review_correction"])
            if role == "review" and data["stage"] == "qa":
                self.assertIn("observed sandbox execution", data["review_scope"])
                self.assertEqual(data["evidence"]["exitCode"], 0)
            return ask(session, role, data, agent, until, sample, **options)

        with patch.object(lead, "ask_model", side_effect=model):
            sid = lead.launch(project["id"], "", sample=True, verify_build=True)
            result = test_workspace.WorkspaceTest.completed(lead, sid)

        self.assertEqual(result["state"], "completed", result["error"])
        self.assertEqual(len(decisions), 2)
        self.assertEqual([agent["number"] for agent in result["agents"]
                          if agent["stage"] == "lead" and agent["role"] == "lead"], [1])
        self.assertEqual(len(lead.store.rows("SELECT id FROM events WHERE kind='review_scope_conflict'")), 1)

    def test_qa_approval_requires_complete_citations_from_the_current_run(self):
        report = {"AC1": "Created task retained after reload.",
                  "AC2": ["Itinerary schedule expanded.", "Itinerary timestamps displayed in local time."]}
        lines = [report["AC1"], *report["AC2"]]

        class Docker(test_workspace.DockerFixture):
            def execute(self, name, workspace, role, source, checks, timeout, log, *, resources=None):
                for line in lines:
                    log(line)
                return super().execute(name, workspace, role, source, checks, timeout, log, resources=resources)

        lead = self.lead(Docker())
        project = lead.create_project("Observed results fixture")
        sid = lead.store.session(project["id"], "Verify the local board.", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        plan = copy.deepcopy(demo.EXAMPLES["lead"])
        for item in plan["criteria"][:2]:
            item["verification"] = "observed"
        attempts = iter(({"AC1": report["AC1"]},
                         {**report, "AC2": [report["AC2"][0], "Invented runtime result."]}, report))

        def model(session, role, data, agent, until, sample, **options):
            if role == "qa":
                return demo.EXAMPLES["qa"]
            for line in lines:
                self.assertIn(line, data["evidence"]["runtime_output"]["text"])
            return {"passed": True, "checks": ["Checked the runner output"], "feedback": "Verified.",
                    "observations": next(attempts)}

        approved = {"lead": plan, "development": demo.EXAMPLES["development"]}
        with patch.object(lead, "ask_model", side_effect=model):
            lead.run_stage(session, lead.repo.checkout(session), "qa", approved, {}, True, None)

        gate = lead.store.row("SELECT state,details FROM gates WHERE session_id=? AND stage='qa'", (sid,))
        self.assertEqual(gate["state"], "passed")
        self.assertEqual(gate["details"]["attempt"], 2)
        self.assertEqual(gate["details"]["review"]["observations"], report)

    def test_qa_review_clips_long_exact_output_citations_to_the_observed_payload(self):
        line = 'Browser API response: ' + ("x" * 280) + '{"score":11}'
        verdict = {"passed": True, "observations": {"AC3": line}}
        normalized = Lead.normalize_review_citations(verdict, line)
        excerpt = normalized["observations"]["AC3"]
        self.assertLessEqual(len(excerpt), 300)
        self.assertEqual(excerpt, '{"score":11}')
        self.assertIn(excerpt, line)

    def test_architecture_repairs_runtime_mode_and_object_fields_with_tool_feedback(self):
        with self.assertRaisesRegex(ValueError, "Static runtime only supports web mode"):
            validate("architecture", {**demo.EXAMPLES["architecture"], "runtime": "static", "mode": "artifact"})
        with self.assertRaisesRegex(ValueError, "must be a string, not a JSON dict"):
            validate("architecture", {**demo.EXAMPLES["architecture"], "dataModel": {"items": []}})
        with self.assertRaisesRegex(ValueError, "supported runtime_modes:"):
            invoke("architecture", "runtime_matrix", {"draft": {"runtime": "static", "mode": "artifact"}})

        lead = self.lead(test_workspace.DockerFixture())
        project = lead.create_project("Architecture repair fixture")
        sid = lead.store.session(project["id"], "Build a local service", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = execution_plan(execution_policy({}), None)
        data = {"request": session["prompt"], "stage": "architecture", "approved": {"lead": demo.EXAMPLES["lead"]}}
        wrong_tool = {"tool_call": {"name": "submit", "draft": {"runtime": "static", "mode": "web"}}}
        invalid_mode = {**demo.EXAMPLES["architecture"], "runtime": "static", "mode": "artifact"}
        invalid_fields = {**demo.EXAMPLES["architecture"], "runtime": "python", "mode": "web",
                          "dataModel": {"telemetry": "object"}}
        corrected = {**demo.EXAMPLES["architecture"], "runtime": "python", "mode": "web"}
        calls = []

        def ask(_session, _role, inputs, _agent, _until, _sample, instruction=None):
            calls.append(inputs)
            if len(calls) == 1:
                return wrong_tool
            if len(calls) == 2:
                return invalid_mode
            if len(calls) == 3:
                return corrected
            return invalid_fields

        with patch.object(lead, "ask", side_effect=ask):
            with lead.agent(session, "architecture", "architecture", 1, data, time.monotonic() + 15) as agent:
                self.assertIn("Supported runtime and mode combinations", agent["persona"])
                self.assertIn("Server-Sent Events", agent["persona"])
                self.assertIn("plain strings", agent["persona"])
                result, evidence = lead.produce(session, "architecture", data, {"lead": demo.EXAMPLES["lead"]},
                                                agent, time.monotonic() + 15, False)

        self.assertEqual(len(calls), 3)
        self.assertIn("Use tool 'runtime_matrix'", calls[1]["tool_feedback"]["result"]["error"])
        self.assertIn("Static runtime only supports web mode", calls[2]["tool_feedback"]["result"]["error"])
        self.assertEqual(result["runtime"], "python")
        self.assertEqual(evidence["runtime_modes"]["static"], ["web"])
        event = lead.store.row("SELECT payload FROM events WHERE session_id=? AND kind='stage_plan_validation'", (sid,))
        self.assertEqual(event["payload"]["stage"], "architecture")

        # Verify dict-field error feedback on an architecture draft too.
        calls.clear()
        with patch.object(lead, "ask", side_effect=[invalid_fields, corrected]):
            with lead.agent(session, "architecture", "architecture", 2, data, time.monotonic() + 15) as agent:
                repaired, _ = lead.produce(session, "architecture", data, {"lead": demo.EXAMPLES["lead"]},
                                           agent, time.monotonic() + 15, False)
        self.assertEqual(repaired["runtime"], "python")

    def test_development_broken_schema_fails_over_and_runtime_contract_names_static_requirements(self):
        pools = []
        calls = []

        def model(settings, _key, persona, data, _timeout):
            if data.get("task") == "choose_agent_model":
                ids = [item["id"] for item in data["available_models"]]
                pools.append((data["role"], ids))
                chosen = "bad-schema" if "bad-schema" in ids else ids[0]
                return json.dumps({"model": chosen, "reason": "Select available model."}), (1, 1)
            if persona.startswith(PERSONAS["review"]):
                return json.dumps({"passed": True, "checks": ["Build"], "feedback": "Accepted."}), (2, 2)
            calls.append((settings["model"], data["runtime_contract"]))
            if settings["model"] == "bad-schema":
                return json.dumps({"final{": 1.0, "files": demo.EXAMPLES["development"]["files"]}), (2, 2)
            return json.dumps(demo.EXAMPLES["development"]), (2, 2)

        lead = self.lead(test_workspace.DockerFixture(), model=model, scan=lambda *_: [])
        base = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "good"})
        provider = with_model_pool(base, [{"id": "bad-schema", "chat": True}, {"id": "good", "chat": True},
                                          {"id": "backup", "chat": True}], {})
        project = lead.create_project("Development schema failover")
        sid = lead.store.session(project["id"], "Build the static web app.", provider)
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        approved = {"lead": demo.EXAMPLES["lead"], "architecture": demo.EXAMPLES["architecture"]}
        artifact = lead.run_stage(session, lead.repo.checkout(session), "development", approved, {}, False, None)

        self.assertEqual(artifact, demo.EXAMPLES["development"])
        self.assertEqual(pools, [
            ("development", ["bad-schema", "good", "backup"]),
            ("development", ["good", "backup"]),
            ("review", ["good", "backup"]),
        ])
        self.assertEqual([name for name, _ in calls], ["bad-schema", "good"])
        self.assertIn('harness.json MUST be exactly {"runtime":"static","mode":"web"}', calls[0][1])
        self.assertIn("QA blocks service workers", calls[0][1])
        failure = lead.store.row("SELECT payload FROM events WHERE session_id=? AND kind='model_format_failure'", (sid,))
        self.assertEqual(failure["payload"]["model"], "bad-schema")

    def test_rate_limited_model_fails_over_and_expired_cooldowns_recover(self):
        pools = []

        def model(settings, _key, _persona, data, _timeout):
            if data.get("task") == "choose_agent_model":
                ids = [item["id"] for item in data["available_models"]]
                pools.append(ids)
                chosen = "throttled" if "throttled" in ids else ids[0]
                return json.dumps({"model": chosen, "reason": "Select available model."}), (1, 1)
            if settings["model"] == "throttled":
                raise ProviderRateLimited(60)
            return json.dumps({"summary": "Recovered response"}), (2, 2)

        lead = self.lead(test_workspace.DockerFixture(), model=model)
        base = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "steady"})
        provider = with_model_pool(base, [{"id": "throttled", "chat": True}, {"id": "steady", "chat": True},
                                          {"id": "backup", "chat": True}], {})
        project = lead.create_project("Rate limit failover")
        sid = lead.store.session(project["id"], "Recover after rate limit", provider)
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        data = {"stage": "architecture", "assignment": "Design the system", "retry_context": None}

        with self.assertRaises(ProviderRateLimited):
            with lead.agent(session, "architecture", "architecture", 1, data, time.monotonic() + 5) as agent:
                lead.ask_model(session, "architecture", data, agent, time.monotonic() + 5, False)

        # Clear in-memory timers to verify both SQLite cooldown persistence and expiry recovery.
        lead.provider_retry_at.clear()
        lead.model_timeout_until.clear()
        with lead.agent(session, "architecture", "architecture", 2, data, time.monotonic() + 5) as agent:
            result = lead.ask_model(session, "architecture", data, agent, time.monotonic() + 5, False)
        self.assertEqual(result, {"summary": "Recovered response"})
        self.assertEqual(pools, [["throttled", "steady", "backup"], ["steady", "backup"]])

        # Age the recorded cooldown past MODEL_TIMEOUT_COOLDOWN and confirm the deployment returns.
        lead.store.write("UPDATE events SET time=datetime('now','-10 minutes') WHERE session_id=? AND kind='model_timeout'",
                         (sid,))
        lead.model_timeout_until.clear()
        with lead.agent(session, "architecture", "architecture", 3, data, time.monotonic() + 5) as agent:
            lead.choose_agent_model(session, "architecture", data, agent, time.monotonic() + 5)
        self.assertEqual(pools[-1], ["throttled", "steady", "backup"])

        # An active endpoint cooldown exceeding the 30s selector budget falls back without failing or quarantining lead.
        lead.provider_retry_at[base["endpoint"]] = time.monotonic() + 57
        before_calls = len(pools)
        before_timeouts = len(lead.store.rows("SELECT id FROM events WHERE session_id=? AND kind='model_timeout'", (sid,)))
        with lead.agent(session, "qa", "qa", 1, {"stage": "qa", "assignment": "Verify"}, time.monotonic() + 120) as agent:
            chosen = lead.choose_agent_model(session, "qa", {"stage": "qa"}, agent, time.monotonic() + 120)
        self.assertIn(chosen["model"], {"throttled", "steady", "backup"})
        self.assertEqual(len(pools), before_calls)
        self.assertEqual(len(lead.store.rows("SELECT id FROM events WHERE session_id=? AND kind='model_timeout'", (sid,))),
                         before_timeouts)

    def test_transient_transport_errors_retry_before_succeeding_or_failing(self):
        attempts = []

        def flaky(_settings, _key, _persona, _data, _timeout):
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise TransientProviderError("502 Bad Gateway")
            if len(attempts) == 2:
                raise http.client.RemoteDisconnected("peer closed connection")
            return '{"summary":"Recovered"}', (2, 2)

        lead = self.lead(test_workspace.DockerFixture(), model=flaky)
        settings = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        project = lead.create_project("Transient transport")
        sid = lead.store.session(project["id"], "Survive gateway glitches", settings)
        with patch.object(lead.closed, "wait", return_value=False) as wait_mock:
            result, _ = lead.call_model(sid, settings, "", "persona", {}, time.monotonic() + 30)
        self.assertEqual(result, '{"summary":"Recovered"}')
        self.assertEqual(attempts, [1, 2, 3])
        self.assertEqual([call.args[0] for call in wait_mock.call_args_list], [1, 3])
        backoffs = lead.store.rows("SELECT payload FROM events WHERE session_id=? AND kind='provider_backoff' ORDER BY id",
                                   (sid,))
        self.assertEqual([row["payload"]["wait_seconds"] for row in backoffs], [1, 3])

        with patch.object(lead, "_call_model", side_effect=TransientProviderError("503 Unavailable")), \
                patch.object(lead.closed, "wait", return_value=False):
            with self.assertRaises(TransientProviderError):
                lead.call_model(sid, settings, "", "persona", {}, time.monotonic() + 30)

    def test_deployment_404_quarantines_model_and_avoids_reselecting_it(self):
        pools = []
        selected = []

        def model(settings, _key, _persona, data, _timeout):
            if data.get("task") == "choose_agent_model":
                ids = [item["id"] for item in data["available_models"]]
                pools.append(ids)
                if settings["model"] == "dead-router":
                    raise ProviderDeploymentError("endpoint returned HTTP 404")
                return json.dumps({"model": ids[0], "reason": "Select available model."}), (1, 1)
            selected.append(settings["model"])
            if settings["model"] == "dead-worker":
                raise ProviderDeploymentError("endpoint returned HTTP 404")
            return json.dumps({"summary": "Healthy deployment response"}), (2, 2)

        lead = self.lead(test_workspace.DockerFixture(), model=model)
        project = lead.create_project("Deployment 404 quarantine")
        base = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "healthy-a"})
        provider = with_model_pool(
            base,
            [{"id": "dead-router", "chat": True}, {"id": "dead-worker", "chat": True},
             {"id": "healthy-a", "chat": True}, {"id": "healthy-b", "chat": True}],
            {},
        )
        sid = lead.store.session(project["id"], "Recover from missing deployment", provider)
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        data = {"stage": "architecture", "assignment": "Define architecture", "retry_context": None}

        # Router fails with 404 (or falls back to dead-worker which fails with 404); both are quarantined.
        with patch("aegis.engine.model_for_role", side_effect=[
            {**base, "model": "dead-router"},
            {**base, "model": "dead-router"},
            {**base, "model": "dead-worker"},
        ]):
            with lead.agent(session, "architecture", "architecture", 1, data, time.monotonic() + 10) as agent:
                with self.assertRaises(ProviderDeploymentError):
                    lead.ask_model(session, "architecture", data, agent, time.monotonic() + 10, False)

        # Next attempt excludes both quarantined 404 deployments from selector pool and picks healthy-a.
        with lead.agent(session, "architecture", "architecture", 2, data, time.monotonic() + 10) as agent:
            result = lead.ask_model(session, "architecture", data, agent, time.monotonic() + 10, False)
        self.assertEqual(result, {"summary": "Healthy deployment response"})
        self.assertEqual(pools[-1], ["healthy-a", "healthy-b"])
        self.assertEqual(selected[-1], "healthy-a")

    def test_specialist_repairs_invalid_schema_once_before_failing(self):
        lead = self.lead(test_workspace.DockerFixture())
        project = lead.create_project("Specialist schema repair")
        sid = lead.store.session(project["id"], "Check behavior", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = execution_plan(execution_policy({}), None)
        plan = {**demo.EXAMPLES["lead"], "specialists": [{
            "name": "Runtime Advisor", "persona": "Specialist", "assignment": "Review runtime",
            "stage": "qa", "criterion": "AC1", "paths": ["index.html"], "deliverable": "Findings",
        }]}
        data = {"request": "Verify page", "approved": {"lead": plan, "architecture": demo.EXAMPLES["architecture"]},
                "operator_notes": []}
        calls = []

        def fake_ask(_session, _role, inputs, _agent, _until, _sample, **_kwargs):
            calls.append(inputs)
            if len(calls) == 1:
                return {"findings": ["Missing summary field."], "recommendations": ["Add summary."]}
            return {"summary": "Repaired specialist summary.", "findings": ["Checked index.html."],
                    "recommendations": ["Keep simulated client telemetry."]}

        with patch.object(lead, "ask", side_effect=fake_ask):
            reports = lead.delegate(session, plan, data, 1, time.monotonic() + 10, True, "parent-1",
                                    stage="qa", source={"index.html": "<main></main>"})
        self.assertEqual(len(calls), 2)
        self.assertIn("Missing or invalid summary", calls[1]["tool_feedback"]["result"]["error"])
        self.assertEqual(reports[0]["report"]["summary"], "Repaired specialist summary.")

    def test_static_qa_plan_receives_contract_and_rejects_sse_content_type(self):
        lead = self.lead(test_workspace.DockerFixture())
        project = lead.create_project("Static QA guard")
        sid = lead.store.session(project["id"], "Static dashboard", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = execution_plan(execution_policy({}), None)
        approved = {
            "lead": demo.EXAMPLES["lead"],
            "architecture": demo.EXAMPLES["architecture"],
            "development": {
                "summary": "Static app",
                "files": {"harness.json": '{"runtime":"static","mode":"web"}', "index.html": "<main></main>"},
            },
        }
        data = lead.context(session, "qa", approved, {}, None, [])
        self.assertIn("plain static HTTP server", data["runtime_contract"])
        self.assertIn("text/event-stream", data["runtime_contract"])

        sse_qa = {
            "summary": "Check SSE",
            "checks": copy.deepcopy(demo.EXAMPLES["qa"]["checks"]),
            "journeys": [{"name": "SSE", "steps": [
                {"action": "goto", "path": "/events", "expect_content_type": "text/event-stream"},
                {"action": "visible", "selector": "body"},
            ]}],
        }
        valid_qa = copy.deepcopy(demo.EXAMPLES["qa"])
        drafts = [sse_qa, valid_qa]
        with lead.agent(session, "qa", "qa", 1, data, time.monotonic() + 10) as agent:
            self.assertIn("plain static HTTP server", agent["persona"])
            with patch.object(lead, "ask", side_effect=lambda *_, **__: drafts.pop(0)):
                artifact, _ = lead.produce(session, "qa", data, approved, agent, time.monotonic() + 10, True)
        self.assertEqual(artifact["journeys"][0]["steps"][0]["path"], "/")
        validation = lead.store.row("SELECT payload FROM events WHERE session_id=? AND kind='qa_plan_validation'", (sid,))
        self.assertIn("text/event-stream", validation["payload"]["message"])
