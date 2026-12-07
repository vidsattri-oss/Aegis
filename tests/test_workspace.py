import copy
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from aegis import demo
from aegis.contracts import DEMO_PASSWORD, DEMO_PASSWORD_ENV, PERSONAS, STAGES, manifest, validate
from aegis.engine import Lead, TERMINAL, model_for_role, with_model_pool
from aegis.integrations import fetch_source, packages, provider_settings
from aegis.role_tools import invoke
from aegis.repository import Repository, github_url
from aegis.sandbox import ContainerCapacity, Docker, execution_plan, execution_policy, session_profile, profile

ROOT = Path(__file__).resolve().parents[1]


def release_verdict(data, verdict):
    if data.get("release_source") and verdict["passed"]:
        verdict["security"] = {"checks": ["Verified the release security evidence and source fixture."], "residual_risks": []}
    return verdict


class PreviewFixture:
    def __init__(self):
        self.url = "http://127.0.0.1:8001"
        self.closed = threading.Event()
        self.on_close = None

    def close(self):
        self.closed.set()
        if self.on_close:
            self.on_close(self)


class DockerFixture:
    """Test double. Only smoke.py exercises the actual container runtime."""
    def __init__(self, failures=0):
        self.failures = failures
        self.names = []
        self.executions = []

    def doctor(self):
        return self.engine_capacity()

    def engine_capacity(self):
        return None

    def external_usage(self, workspace):
        return None

    def probe_mounts(self, directory):
        pass

    def clean_orphans(self, _):
        pass

    @contextmanager
    def role(self, name, workspace, role, timeout, *, resources=None):
        self.names.append((name, role))
        yield lambda tool, arguments, remaining: invoke(role, tool, arguments)

    def execute(self, name, workspace, role, source, checks, timeout, log, *, resources=None):
        self.executions.append(role)
        if role == "qa":
            assert (source / "index.html").exists()
            assert json.loads((checks / "journeys.json").read_text())
            if self.failures > 0:
                self.failures -= 1
                log("Browser test fixture failed. bearer sample-sensitive-value")
                raise TimeoutError("Browser fixture expired")
        log("Execution fixture completed")
        return {"execution": "fixture", "exitCode": 0}

    def preview(self, name, workspace, directory, lifetime, *, resources=None):
        return PreviewFixture()


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    def lead(self, docker, **kwargs):
        instance = Lead(Path(self.temporary.name), docker=docker, **kwargs)
        self.addCleanup(instance.close)
        return instance

    @staticmethod
    def completed(lead, sid):
        # Coverage instruments each worker subprocess, including those started during retries.
        expires = time.monotonic() + 90
        while time.monotonic() < expires:
            result = lead.get(sid)
            if result["state"] in TERMINAL:
                return lead.store.summary(sid)
            time.sleep(0.02)
        raise TimeoutError(f"Session fixture stalled in {result['stage']} ({result['state']})")

    def test_lead_sizes_stay_within_operator_limits_and_use_standard_after_failure(self):
        plan = copy.deepcopy(demo.EXAMPLES["lead"])
        plan["crew_notes"] = {"development": "Keep the example data deterministic."}
        plan["sandbox_sizes"] = {"build": "compact", "specialist": "compact"}
        validate("lead", plan)
        policy = execution_plan(execution_policy({"overrides": {"build": {"ram": 384}}}), None)
        normal = profile("build", policy)
        compact = session_profile("build", policy, plan)
        self.assertLess(compact["cpu"], normal["cpu"])
        self.assertEqual({**compact, "cpu": normal["cpu"]}, normal)
        self.assertEqual(session_profile("build", policy, plan, 2), normal)
        flags = Docker.args("runner", "workspace", "build", resources=compact)
        self.assertIn("--network=none", flags)
        self.assertIn("--read-only", flags)
        with self.assertRaisesRegex(ValueError, "compact or standard"):
            validate("lead", {**plan, "sandbox_sizes": {"preview": "compact"}})

    def test_release_blocks_new_dependency_advisories_before_execution(self):
        coordinates = [("PyPI", "sample-package", "1.0")]

        def scan(dependencies, timeout):
            self.assertEqual(dependencies, coordinates)
            self.assertGreater(timeout, 0)
            return [{"package": "sample-package", "version": "1.0", "id": "OSV-fixture"}]

        docker = DockerFixture()
        lead = self.lead(docker, scan=scan)
        project = lead.create_project("Release advisory check")
        sid = lead.store.session(project["id"], "Build", lead.provider())
        with patch("aegis.engine.packages", return_value=coordinates):
            with self.assertRaisesRegex(ValueError, "Release blocked.*OSV-fixture"):
                lead.verify(lead.get(sid), "deploy", {}, {"development": {"files": demo.FILES}},
                            {"id": None}, time.monotonic() + 3, True, profile("release"))
        self.assertEqual(docker.executions, [])

    def test_specialists_run_concurrently_and_report_in_plan_order(self):
        lead = self.lead(DockerFixture())
        project = lead.create_project("Parallel crew")
        sid = lead.store.session(project["id"], "Improve the task board", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        assignments = [{"name": name, "persona": "Review a specific user journey", "assignment": assignment}
                       for name, assignment in (("Keyboard", "Inspect focus order"), ("State", "Inspect persistence"))]
        plan = {"specialists": assignments, "criteria": [{"id": "AC1", "description": "The board works"}]}
        both_started = threading.Barrier(2, timeout=5)
        second_finished = threading.Event()
        retry = {"message": "The first plan missed focus restoration"}

        def ask(session, role, data, agent, until, sample):
            index = assignments.index(data["specialist"])
            self.assertIn("attempt 2", agent["persona"])
            self.assertEqual(data["retry_context"], retry)
            other = assignments[1 - index]
            self.assertEqual(data["other_assignments"], [{"name": other["name"], "assignment": other["assignment"]}])
            self.assertEqual(data["criteria"], plan["criteria"])
            self.assertEqual(data["repository"], {"commit": "pinned"})
            both_started.wait()
            if index == 0:
                self.assertTrue(second_finished.wait(5))
            return {"summary": data["specialist"]["name"], "findings": ["Finding"], "recommendations": ["Check"]}

        def record(*args):
            result = submit(*args)
            if result["summary"] == "State":
                second_finished.set()
            return result

        submit = lead.role_tool
        with patch.object(lead, "ask", side_effect=ask), patch.object(lead, "role_tool", side_effect=record):
            reports = lead.delegate(session, plan, {"retry_context": retry, "repository": {"commit": "pinned"}},
                                    2, time.monotonic() + 12, True, "lead-attempt")
        self.assertEqual([report["name"] for report in reports], ["Keyboard", "State"])
        self.assertEqual(len({report["attempt"] for report in reports}), 2)
        self.assertFalse(lead.capacity.report()["holds"])
        events = lead.store.rows("SELECT payload FROM events WHERE session_id=? AND kind='delegated'", (sid,))
        self.assertEqual({event["payload"]["parent"] for event in events}, {"lead-attempt"})

    def test_failed_specialist_round_keeps_other_worker_report(self):
        lead = self.lead(DockerFixture())
        project = lead.create_project("Specialist recovery")
        sid = lead.store.session(project["id"], "Review the board", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        plan = {"specialists": [{"name": name, "assignment": name} for name in ("First", "Second")]}
        failed = threading.Event()
        cleaned_up = threading.Event()

        def specialist(session, plan, data, assignment, *args):
            if assignment["name"] == "First":
                failed.set()
                raise ValueError("First assessment failed")
            self.assertTrue(failed.wait(5))
            cleaned_up.set()
            return {"name": "Second"}

        with patch.object(lead, "run_specialist", side_effect=specialist):
            self.assertEqual(lead.delegate(session, plan, {}, 1, time.monotonic() + 12, True, "lead-attempt"),
                             [{"name": "Second"}])
        self.assertTrue(cleaned_up.is_set())
        event = lead.store.row("SELECT payload FROM events WHERE session_id=? AND kind='specialist_skipped'", (sid,))
        self.assertEqual(event["payload"]["name"], "First")

    def test_scoped_specialists_distribute_models_and_validate_source_handoffs(self):
        for role in ("developer", "unsupported", None, [], {}):
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "Unknown agent role"):
                validate(role, {"summary": "A summary alone"})
        lead = self.lead(DockerFixture())
        project = lead.create_project("Scoped specialists")
        sid = lead.store.session(project["id"], "Review the changed board", provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        plan = copy.deepcopy(demo.EXAMPLES["lead"])
        plan["specialists"] = [
            {"name": name, "persona": "UI review", "assignment": assignment, "stage": "qa", "criterion": "AC1",
             "paths": [path], "deliverable": "One actionable test"}
            for name, assignment, path in (("Navigation", "Check navigation", "app.js"),
                                            ("Layout", "Check layout", "styles.css"))
        ]
        validate("lead", plan)
        for missing in ("stage", "criterion", "paths", "deliverable"):
            incomplete = {key: value for key, value in plan["specialists"][0].items() if key != missing}
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "specialist assignment"):
                validate("lead", {**plan, "specialists": [incomplete]})
        with self.assertRaisesRegex(ValueError, "specialist assignment"):
            validate("lead", {**plan, "specialists": [{"name": "Old", "persona": "Review", "assignment": "Check"}]})
        with self.assertRaisesRegex(ValueError, "Unknown specialist stage or criterion"):
            validate("lead", {**plan, "specialists": [{**plan["specialists"][0], "criterion": "AC99"}]})
        with self.assertRaisesRegex(ValueError, "Unknown specialist stage or criterion"):
            validate("lead", {**plan, "specialists": [{**plan["specialists"][0], "stage": ["qa"]}]})
        with self.assertRaisesRegex(ValueError, "distinct names and assignments"):
            validate("lead", {**plan, "specialists": plan["specialists"][:1] * 2})

        deployments = [{"id": name, "chat": True} for name in ("small", "large")]
        settings = with_model_pool({}, deployments, {})
        self.assertNotEqual(model_for_role(settings, "specialist", sid, 0)["model"],
                            model_for_role(settings, "specialist", sid, 1)["model"])
        pinned = with_model_pool({}, deployments, {"specialist": "small"})
        self.assertEqual(model_for_role(pinned, "specialist", sid, 1)["model"], "small")

        def report(_session, _role, data, agent, _until, _sample):
            assignment = data["specialist"]
            self.assertIn("Specialist role " + assignment["name"], agent["persona"])
            self.assertIn("Expertise " + assignment["persona"], agent["persona"])
            path = assignment["paths"][0]
            self.assertEqual(set(data["source"]), {path})
            self.assertEqual([item["id"] for item in data["criteria"]], ["AC1"])
            self.assertEqual(data["repository"], {"commit": "pinned"})
            quote = data["source"][path] if agent["worker_index"] == 0 else "This line did not come from the excerpt."
            return {"summary": "Review finding", "findings": ["Check interaction"], "recommendations": ["Add the check"],
                    "evidence": [{"path": path, "quote": quote}]}

        data = {"approved": {"development": {"summary": "Read the changed board."}},
                "repository": {"commit": "pinned", "excerpts": {"private.txt": "outside assignment"}}}
        source = {"app.js": "The navigation is keyboard accessible.", "styles.css": "The board uses a two column layout."}
        with patch.object(lead, "ask", side_effect=report):
            self.assertEqual(lead.delegate(session, plan, data, 1, time.monotonic() + 10, True, "lead-attempt"), [])
            results = lead.delegate(session, plan, data, 1, time.monotonic() + 10, True, "lead-attempt", stage="qa", source=source)
        self.assertEqual([(item["name"], item["stage"], item["criterion"]) for item in results], [("Navigation", "qa", "AC1")])
        skipped = lead.store.row("SELECT payload FROM events WHERE session_id=? AND kind='specialist_skipped'", (sid,))
        self.assertIn("assigned source excerpt", skipped["payload"]["message"])

    def test_pipeline_retries_qa_and_merges_its_verified_build(self):
        class RuntimeEvidenceDocker(DockerFixture):
            def execute(self, name, workspace, role, source, checks, timeout, log, *, resources=None):
                if role == "qa" and self.failures == 0:
                    log('Observed HTTP 200. bearer sample-sensitive-value\n' + 'x' * 17_000 + '\nQA assertion passed.')
                return super().execute(name, workspace, role, source, checks, timeout, log, resources=resources)

        docker = RuntimeEvidenceDocker(failures=1)
        lead = self.lead(docker)
        project = lead.store.project("Workshop", "")
        ask = lead.ask_model

        def verify_reviewer_input(session, role, data, agent, until, sample, **options):
            if role == "review" and data["stage"] == "qa":
                evidence = data["evidence"]
                self.assertEqual(evidence["schema_validation"], "passed")
                self.assertNotIn("contract", evidence)
                self.assertEqual(data["verified_evidence"]["schema_validation"], "passed")
                self.assertEqual(evidence["runtime_scope"]["environment"], "local sandbox")
                self.assertTrue(evidence["runtime_scope"]["runner_executed_browser_journeys"])
                submission = data["candidate"]
                self.assertIn("local sandbox runner completed", submission["summary"])
                self.assertEqual(submission["planned_checks"], demo.EXAMPLES["qa"]["checks"])
                self.assertEqual(submission["execution_report"]["scope"], evidence["runtime_scope"])
                self.assertEqual(submission["execution_report"]["exit_code"], 0)
                self.assertTrue(submission["execution_report"]["output_available"])
                self.assertNotIn("status", submission["execution_report"])
                output = evidence["runtime_output"]
                self.assertTrue(output["truncated"])
                self.assertIn("Observed HTTP 200. [REDACTED]", output["text"])
                self.assertIn("QA assertion passed.", output["text"])
                self.assertNotIn("sample-sensitive-value", output["text"])
            return ask(session, role, data, agent, until, sample, **options)

        with patch.object(lead, "ask_model", side_effect=verify_reviewer_input):
            sid = lead.launch(project["id"], "", sample=True)
            result = self.completed(lead, sid)
        self.assertEqual(result["state"], "completed", result["error"])
        self.assertEqual([gate["stage"] for gate in result["gates"]], ["lead", *STAGES])
        self.assertTrue(all(gate["state"] == "passed" and gate["commit_sha"] for gate in result["gates"]))
        release = result["gates"][-1]["details"]
        self.assertEqual(release["evidence"]["security_review"]["isolation"]["network"], "none")
        self.assertEqual(release["evidence"]["security_review"]["mode"], "practice")
        self.assertIn("security", release["reviews"][0]["review"])
        self.assertEqual(docker.executions, ["deploy", "qa", "qa", "deploy"])
        self.assertEqual(len(docker.names), len({name for name, _ in docker.names}))
        qa = [agent for agent in result["agents"] if agent["role"] == "qa"]
        self.assertEqual([agent["status"] for agent in qa], ["Retried", "Success"])
        self.assertEqual(result["gates"][-2]["artifact"]["execution_report"]["attempt_id"], qa[-1]["id"])
        report = lead.store.row("SELECT payload FROM events WHERE attempt_id=? AND kind='qa_execution_report'", (qa[-1]["id"],))
        self.assertEqual(report["payload"], result["gates"][-2]["artifact"]["execution_report"])
        log = lead.store.rows("SELECT payload FROM events WHERE attempt_id=? AND kind='execution_log'", (qa[0]["id"],))
        self.assertIn("[REDACTED]", log[0]["payload"]["output"])
        branch = lead.repo.git(lead.repo.root, "branch", "--merged", "main").stdout
        self.assertIn(result["branch"], branch)
        main = lead.repo.root
        self.assertTrue((main / f"projects/{project['id']}/app/index.html").is_file())
        self.assertEqual(len(list((main / f".omni/sessions/{sid}/audit").glob("*.json"))), 1)
        with ZipFile(result["bundle"]) as artifact:
            self.assertIn("index.html", artifact.namelist())
            self.assertEqual(json.loads(artifact.read(".omni-build.json"))["session"], sid)
        self.assertTrue(result["preview"])
        lead.change_preview(sid, False)
        self.assertIsNone(lead.get(sid)["preview"])
        self.assertTrue(lead.change_preview(sid, True))

    def test_release_recovery_keeps_original_merge_after_main_advances(self):
        lead = self.lead(DockerFixture())
        first_project = lead.create_project("Interrupted release")
        second_project = lead.create_project("Later release")
        interrupted = threading.Event()

        def stop_before_recording_release(*args, **kwargs):
            interrupted.set()
            raise SystemExit("Fixture stops the worker before recording the release")

        with patch.object(lead.store, "release", side_effect=stop_before_recording_release):
            first = lead.launch(first_project["id"], "", sample=True)
            self.assertTrue(interrupted.wait(90), "First session did not reach release recording")
        self.assertEqual(lead.get(first)["state"], "running")
        original_merge = lead.repo.git(lead.repo.root, "rev-parse", "main").stdout.strip()
        original_attempts = lead.store.summary(first)["agents"]

        second = lead.launch(second_project["id"], "", sample=True)
        self.assertEqual(self.completed(lead, second)["state"], "completed")
        later_merge = lead.repo.git(lead.repo.root, "rev-parse", "main").stdout.strip()
        self.assertNotEqual(later_merge, original_merge)
        lead.close()

        resumed = self.lead(DockerFixture())
        result = self.completed(resumed, first)
        self.assertEqual(result["state"], "completed", result["error"])
        self.assertEqual(result["agents"], original_attempts)
        releases = resumed.store.rows("SELECT payload FROM events WHERE session_id=? AND kind='released'", (first,))
        self.assertEqual([release["payload"]["commit"] for release in releases], [original_merge])
        self.assertEqual(resumed.repo.git(resumed.repo.root, "rev-parse", "main").stdout.strip(), later_merge)

    def test_github_sessions_commit_to_source_history_and_learn_from_verified_work(self):
        root = Path(self.temporary.name)
        upstream = root / "upstream"
        source = root / "source"
        source.mkdir()
        git = Repository.git
        git(root, "init", "--bare", "--initial-branch=main", str(upstream))
        git(source, "init", "--initial-branch=main")
        Repository.write_files(source, {**demo.FILES, "README.md": "Keep this file.\n", "obsolete.txt": "Remove this."})
        (source / "asset.bin").write_bytes(b"\x00\xff")
        git(source, "add", "-A")
        git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-m", "Base project")
        base = git(source, "rev-parse", "HEAD").stdout.strip()
        git(source, "push", str(upstream), "HEAD:refs/heads/main")
        url = "https://github.com/example/fieldwork.git"
        observed = {}
        specialist = {"name": "Acceptance specialist", "persona": "Focus on observable user flows.",
                      "assignment": "Read the README and suggest acceptance checks.", "stage": "architecture",
                      "criterion": "AC1", "paths": ["README.md"], "deliverable": "An acceptance check for the existing UI"}

        def model(settings, key, persona, data, timeout):
            role = next(role for role, instruction in PERSONAS.items() if persona.startswith(instruction))
            if role == "specialist":
                self.assertEqual(set(data["repository"]), {"commit", "branch"})
                self.assertEqual(data["source"], {"README.md": "Keep this file.\n"})
            else:
                self.assertEqual(data["repository"]["url"], url)
            observed[role] = data["agent_playbook"]["revision"]
            if role == "research" and "round" in data:
                value = {"urls": [demo.SOURCE] if data["round"] == 1 else [], "done": True}
            elif role == "review":
                value = {"passed": True, "checks": ["Verified acceptance evidence"], "feedback": "Approved."}
            elif role == "specialist":
                self.assertEqual(data["specialist"], specialist)
                value = {"summary": "Use the existing UI.", "findings": ["The project includes a README."],
                         "recommendations": ["Test the changed title."]}
            else:
                value = copy.deepcopy(demo.EXAMPLES[role])
                if role == "lead":
                    value["specialists"] = [specialist]
                if role == "development":
                    prior = data["previous_source"]
                    self.assertEqual(prior["README.md"], "Keep this file.\n")
                    self.assertNotIn("asset.bin", prior)
                    value["files"] = {"index.html": prior["index.html"] + "\n<!-- approved edit -->\n"}
                    value["remove"] = ["obsolete.txt"] if "obsolete.txt" in prior else []
            return json.dumps(release_verdict(data, value)), (0, 0)

        def local_transport(cwd, *args, **options):
            return git(cwd, *(str(upstream) if arg == url else arg for arg in args), **options)

        docker = DockerFixture()
        lead = self.lead(docker, model=model, scan=lambda *_: [],
                         fetch=lambda *args: {"url": args[0], "excerpt": "Verified source fixture."})
        lead.configure({"kind": "compatible", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        with patch.object(lead.repo, "git", side_effect=local_transport):
            race = lead.create_project("GitHub fixture", repository=url.removesuffix(".git"), branch="main")
            lead.store.remember(race["id"], [("decision", "Project scope", "Use a secluded build fixture.")])
            self.assertEqual(lead.store.retrieve("secluded"), [])
            self.assertEqual(len(lead.store.retrieve("secluded", project=race["id"])), 1)
            sid = lead.launch(race["id"], "Update the existing Fieldwork page.")
            first = self.completed(lead, sid)
            self.assertEqual(first["state"], "completed", first["error"])
            self.assertEqual(first["github_base"], base)
            self.assertEqual(set(observed), set(PERSONAS))
            self.assertIn("specialist", [role for _, role in docker.names])
            commit = first["github_commit"]
            self.assertEqual(git(lead.repo.root, "rev-parse", commit + "^").stdout.strip(), base)
            self.assertEqual(git(lead.repo.root, "show", commit + ":README.md").stdout, "Keep this file.\n")
            self.assertEqual(git(lead.repo.root, "show", commit + ":asset.bin", binary=True).stdout, b"\x00\xff")
            self.assertNotIn("obsolete.txt", git(lead.repo.root, "ls-tree", "-r", "--name-only", commit).stdout)
            self.assertFalse(git(upstream, "branch", "--list", "aegis/*").stdout.strip())
            published = lead.publish(sid)
            self.assertEqual(git(upstream, "rev-parse", published["branch"]).stdout.strip(), commit)
            self.assertEqual(git(upstream, "rev-parse", "main").stdout.strip(), base)
            self.assertEqual(lead.publish(sid), published)
            self.assertEqual(lead.dream()["playbooks_revised"], len(PERSONAS))
            self.assertEqual(lead.dream()["playbooks_revised"], 0)
            self.assertEqual(lead.store.playbook(lead.create_project("Isolated")["id"], "development")["revision"], 0)
            second = self.completed(lead, lead.launch(race["id"], "Make another edit to the existing page."))
            self.assertEqual(second["state"], "completed", second["error"])
            self.assertEqual(second["github_base"], commit)
            self.assertTrue(all(revision == 1 for revision in observed.values()), observed)

    def test_empty_github_project_can_publish_a_first_session(self):
        root = Path(self.temporary.name)
        upstream = root / "upstream"
        git = Repository.git
        git(root, "init", "--bare", "--initial-branch=main", str(upstream))
        url = "https://github.com/example/empty.git"

        def local_transport(cwd, *args, **options):
            return git(cwd, *(str(upstream) if arg == url else arg for arg in args), **options)

        def model(settings, key, persona, data, timeout):
            if persona.startswith(PERSONAS["review"]):
                value = {"passed": True, "checks": ["Verified generated source"], "feedback": "Approved."}
            elif data["stage"] == "research" and "round" in data:
                value = {"done": bool(data["evidence"]), "urls": [] if data["evidence"] else [demo.SOURCE]}
            else:
                value = demo.EXAMPLES[data["stage"]]
            return json.dumps(release_verdict(data, value)), (0, 0)

        lead = self.lead(DockerFixture(), model=model, scan=lambda *_: [],
                         fetch=lambda url, *_: {"url": url, "excerpt": "Verified source fixture."})
        lead.configure({"kind": "compatible", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        with patch.object(lead.repo, "git", side_effect=local_transport):
            project = lead.create_project("Empty GitHub project", repository=url)
            base = lead.repo.github_head(project["id"])
            self.assertEqual(lead.repo.github_inventory(base), {})
            self.assertEqual(git(upstream, "for-each-ref").stdout, "")

            sid = lead.launch(project["id"], demo.PROMPT)
            session = self.completed(lead, sid)
            self.assertEqual(session["state"], "completed", session["error"])
            self.assertEqual(session["github_base"], base)
            self.assertEqual(git(upstream, "for-each-ref").stdout, "")
            published = lead.publish(sid)
            commit = git(upstream, "rev-parse", published["branch"]).stdout.strip()
            self.assertEqual(commit, session["github_commit"])

            with self.assertRaisesRegex(ValueError, "no readable default branch"):
                lead.create_project("Missing default", repository=url)
            explicit = lead.create_project("Explicit source", repository=url, branch=published["branch"])
            self.assertEqual(lead.repo.github_head(explicit["id"]), commit)
            git(upstream, "symbolic-ref", "HEAD", "refs/heads/" + published["branch"])
            default = lead.create_project("Default source", repository=url)
            self.assertEqual(lead.repo.github_head(default["id"]), commit)

    def test_github_repository_urls_cannot_supply_credentials_or_another_host(self):
        for value in ("file:///tmp/repo", "https://github.com.evil.test/user/repo",
                      "https://token@github.com/user/repo", "https://github.com/user/repo?token=secret"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                github_url(value)

    def test_exhausted_qa_gate_prevents_release_and_can_resume(self):
        docker = DockerFixture(failures=3)
        lead = self.lead(docker)
        project = lead.store.project("Workshop", "")
        sid = lead.launch(project["id"], "", sample=True)
        result = self.completed(lead, sid)
        self.assertEqual(result["state"], "failed")
        self.assertEqual([gate["stage"] for gate in result["gates"]], ["lead", *STAGES[:-1]])
        self.assertFalse(result["bundle"])
        self.assertFalse((lead.repo.root / "projects").is_dir())
        lead.retry(sid)
        resumed = self.completed(lead, sid)
        self.assertEqual(resumed["state"], "completed", resumed["error"])
        self.assertEqual([gate["commit_sha"] for gate in resumed["gates"][:5]],
                         [gate["commit_sha"] for gate in result["gates"][:5]])
        self.assertEqual(len([agent for agent in resumed["agents"] if agent["role"] == "research"]), 1)

    def test_telemetry_filters_role_stage_and_attempt_across_retries(self):
        lead = self.lead(DockerFixture(failures=1))
        project = lead.store.project("Trace filters", "")
        sid = lead.launch(project["id"], "", sample=True)
        result = self.completed(lead, sid)
        self.assertEqual(result["state"], "completed", result["error"])
        review = lead.store.telemetry(sid, role="review", stage="research")["events"]
        self.assertTrue(review)
        self.assertTrue(all(item["role"] == "review" and item["stage"] == "research" for item in review))
        qa_attempts = [agent for agent in result["agents"] if agent["role"] == "qa"]
        retry = qa_attempts[0]["id"]
        retry_events = lead.store.telemetry(sid, role="qa", stage="qa", attempt=retry)["events"]
        self.assertTrue(any(item["kind"] == "execution_log" and "[REDACTED]" in item["excerpt"]
                            for item in retry_events))
        self.assertEqual({item["attempt_id"] for item in retry_events}, {retry})
        self.assertFalse(lead.store.telemetry(sid, stage="research", attempt=retry)["events"])
        stage = lead.store.telemetry(sid, stage="research")["events"]
        self.assertTrue(any(item["kind"] == "gate_passed" and item["attempt_id"] is None for item in stage))
        first = lead.store.telemetry(sid, limit=3)
        self.assertEqual(first["events"][0]["id"], result["event_revision"])
        after = lead.store.telemetry(sid, before=first["before"], limit=3)
        self.assertEqual(len(after["events"]), 3)
        self.assertLess(after["events"][0]["id"], first["events"][-1]["id"])
        selected = next(agent for agent in result["agents"] if agent["id"] == retry)
        self.assertIn("time", selected["latest_event"])
        self.assertIn("Browser fixture expired", selected["error"])
        lead.store.event(sid, "tool_call", {"tool": "model.chat", "model": "fixture-model"}, retry)
        lead.store.event(sid, "provider_backoff", {"model": "fixture-model", "wait_seconds": 4, "retry": 2}, retry)
        updated = lead.store.summary(sid)
        selected = next(agent for agent in updated["agents"] if agent["id"] == retry)
        self.assertEqual(selected["model"], "fixture-model")
        self.assertEqual(selected["latest_event"]["kind"], "provider_backoff")
        self.assertEqual(selected["latest_event"]["wait_seconds"], 4)
        page = lead.store.telemetry(sid, attempt=retry)
        self.assertIn("Waiting 4 seconds", page["events"][0]["excerpt"])
        self.assertEqual(page["events"][0]["time"], selected["latest_event"]["time"])

    def test_model_responses_with_potential_credentials_are_never_logged(self):
        decoded_only = r'{"summary":"Unpublished draft","files":{"case.py":"# password: \u0066ixture-value"}}'
        serialized_only = '{"summary":"Unpublished draft","password":"fixture-value"}'
        mixed = r'{"summary":"Unpublished draft","passw\u006frd":"fixture-value","files":{"case.py":"token = \u0061nother-value"}}'
        public_fixture = {"summary": "Local sign-in", "files": {
            "README.md": f"Demo password: {DEMO_PASSWORD}\nLocal testing only.",
            "login.js": ("const password = process.env.AEGIS_DEMO_PASSWORD;\nconst token = crypto.randomUUID();\n"
                         "const demoPassword = process.env.AEGIS_DEMO_PASSWORD;\n"
                         "sessions[user].token = crypto.randomBytes(24).toString('hex');\n"
                         "const account = { password: config.demoPassword };"),
            "login.py": 'password = os.getenv("AEGIS_DEMO_PASSWORD")\nsecret = secrets.token_urlsafe(32)',
        }}
        candidates = iter((decoded_only, serialized_only, mixed, json.dumps(public_fixture)))

        def model(config, key, persona, data, timeout):
            self.assertIn(f"{DEMO_PASSWORD_ENV}={DEMO_PASSWORD}", persona)
            self.assertIn("keep demo sign-in disabled when it is unset", persona)
            return next(candidates), (2, 2)

        lead = self.lead(DockerFixture(), model=model)
        project = lead.store.project("Credential handling fixture", "")
        provider = provider_settings({"kind": "compatible", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        sid = lead.store.session(project["id"], "Build a local example.", provider)
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        self.assertEqual(lead.store.redact(decoded_only), decoded_only)
        self.assertEqual(lead.store.redact(json.loads(serialized_only)), json.loads(serialized_only))

        for number in (1, 2, 3):
            until = time.monotonic() + 10
            with self.subTest(attempt=number):
                with self.assertRaisesRegex(ValueError, "Regenerate without private credential values") as failure:
                    with lead.agent(session, "development", "development", number, {}, until) as agent:
                        lead.ask_model(session, "development", {}, agent, until, False)
                candidate = failure.exception.redacted_candidate
                if number == 1:
                    self.assertEqual(candidate["files"]["case.py"], "# [REDACTED]")
                else:
                    self.assertIsNone(candidate)

        results = lead.store.rows("SELECT payload FROM events WHERE session_id=? AND kind='tool_result' ORDER BY id",
                                  (sid,))
        self.assertEqual(len(results), 3)
        for row in results:
            self.assertIn("Candidate appeared to contain a secret", row["payload"]["error"])
            self.assertEqual(row["payload"]["usage"], [2, 2])
            self.assertNotIn("output", row["payload"])
        self.assertIn("case.py (line 1, credential-like assignment)", results[0]["payload"]["error"])
        self.assertNotIn("fixture-value", repr(results))
        self.assertNotIn("Unpublished draft", repr(lead.store.rows("SELECT * FROM events WHERE session_id=?", (sid,))))

        until = time.monotonic() + 10
        with lead.agent(session, "development", "development", 4, {}, until) as agent:
            self.assertEqual(lead.ask_model(session, "development", {}, agent, until, False), public_fixture)
        release_data = lead.context(session, "deploy", {"development": public_fixture}, {}, None, [])
        self.assertEqual(release_data["approved"]["development"]["readme"], public_fixture["files"]["README.md"])
        self.assertTrue(release_data["local_demo_auth"])
        for private in (f"password: {DEMO_PASSWORD}-other", f"token: {DEMO_PASSWORD}", f"bearer {DEMO_PASSWORD}"):
            self.assertNotIn(DEMO_PASSWORD, lead.store.redact(private))
        for literal in ('token = "crypto.randomUUID()"', 'password = "private-fixture-value"'):
            self.assertIn("[REDACTED]", lead.store.redact(literal))
        lead.store.redact.add(DEMO_PASSWORD)
        self.assertNotIn(DEMO_PASSWORD, lead.store.redact(public_fixture)["files"]["README.md"])

    def test_developer_repairs_redacted_candidate_without_regenerating_valid_source(self):
        calls = []

        def model(settings, key, persona, data, timeout):
            if persona.startswith(PERSONAS["review"]):
                return json.dumps({"passed": True, "checks": ["Build evidence"], "feedback": "Accepted."}), (2, 2)
            calls.append(data)
            draft = copy.deepcopy(demo.EXAMPLES["development"])
            if len(calls) == 1:
                draft["files"]["app.js"] += '\n// password: private-fixture-value\n'
            else:
                prior = data["rejected_candidate"]
                self.assertNotIn("private-fixture-value", json.dumps(prior))
                self.assertIn("[REDACTED]", prior["files"]["app.js"])
                self.assertEqual(prior["files"]["index.html"], demo.FILES["index.html"])
                self.assertIn("Repair rejected_candidate", persona)
                config = json.loads(draft["files"]["harness.json"])
                draft["files"]["harness.json"] = json.dumps({**config, "description": "Local planner"})
            return json.dumps(draft), (2, 2)

        docker = DockerFixture()
        lead = self.lead(docker, model=model, scan=lambda *_: [])
        project = lead.store.project("Credential repair", "")
        settings = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        sid = lead.store.session(project["id"], "Build a local planner.", settings)
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        tree = lead.repo.checkout(session)
        artifact = lead.run_stage(session, tree, "development", {"architecture": demo.EXAMPLES["architecture"]},
                                  {}, False, None)
        self.assertEqual(json.loads(artifact["files"]["harness.json"]), json.loads(demo.FILES["harness.json"]))
        self.assertEqual(artifact["files"]["app.js"], demo.FILES["app.js"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(docker.executions, ["deploy"])
        self.assertNotIn("private-fixture-value", repr(lead.store.rows("SELECT * FROM events WHERE session_id=?", (sid,))))
        lead.repo.git(tree, "rm", "-f", lead.repo.artifact_path(session, "development"))
        lead.repo.git(tree, "commit", "-m", "Fixture removes approval to exercise metadata recovery")
        lead.store.gate(sid, "development", "failed", details={"error": "harness.json contains unsupported keys"})
        recovered = lead.run_stage(session, tree, "development", {"architecture": demo.EXAMPLES["architecture"]},
                                   {}, False, None)
        self.assertEqual(recovered["files"], artifact["files"])
        self.assertEqual(len(calls), 2)

    def test_build_agents_see_offline_cache_availability_without_host_paths(self):
        lead = self.lead(DockerFixture())
        project = lead.store.project("Cache fixture", "")
        sid = lead.store.session(project["id"], "Build a local app.", lead.provider())
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        with patch("aegis.engine.environment", side_effect=lambda name: "/fixture/wheels" if name == "AEGIS_WHEELHOUSE" else None):
            for stage in ("lead", "architecture", "development"):
                data = lead.context(session, stage, {}, {}, None, [])
                self.assertEqual(data["offline_dependency_caches"], {"PyPI": True, "npm": False})
                self.assertNotIn("/fixture/wheels", repr(data))
            with lead.agent(session, "development", "development", 1, data, time.monotonic() + 10) as agent:
                self.assertIn("If the runtime's cache is unavailable, use the standard library", agent["persona"])

    def test_development_repairs_manifest_against_approved_architecture(self):
        architecture = {**demo.EXAMPLES["architecture"], "runtime": "node", "mode": "artifact"}
        wrong_runtime = {"summary": "Draft in the wrong runtime", "files": {
            "harness.json": json.dumps({"runtime": "python", "mode": "artifact", "entrypoint": "main.py"}),
            "main.py": 'print("fixture")', "test_main.py": "import unittest",
        }}
        corrected = {"summary": "Node artifact", "files": {
            "harness.json": json.dumps({"runtime": "node", "mode": "artifact", "entry": "main.cjs"}),
            "main.cjs": 'console.log("fixture");', "main.test.cjs": 'require("node:test")("fixture", () => {});',
        }}
        missing_entry = {**corrected["files"], "harness.json": json.dumps({"runtime": "node", "mode": "artifact"})}
        with self.assertRaisesRegex(ValueError, 'requires an "entry" path'):
            manifest(missing_entry, architecture=architecture)
        inputs = []

        def model(settings, key, persona, data, timeout):
            if persona.startswith(PERSONAS["review"]):
                return json.dumps({"passed": True, "checks": ["Build evidence"], "feedback": "Accepted."}), (2, 2)
            inputs.append(data)
            if len(inputs) == 1:
                return json.dumps(wrong_runtime) + "\n{}", (2, 2)
            return json.dumps(wrong_runtime if len(inputs) == 2 else corrected), (2, 2)

        docker = DockerFixture()
        lead = self.lead(docker, model=model, scan=lambda *_: [])
        project = lead.store.project("Approved architecture fixture", "")
        settings = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        sid = lead.store.session(project["id"], "Build a local artifact.", settings)
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        artifact = lead.run_stage(session, lead.repo.checkout(session), "development", {"architecture": architecture}, {}, False, None)
        self.assertEqual(artifact, corrected)
        self.assertEqual(len(inputs), 3)
        self.assertIn("Use runtime node and mode artifact", inputs[0]["runtime_contract"])
        self.assertIn("exactly one JSON object", inputs[1]["retry_context"]["message"])
        self.assertIn("requires runtime node and mode artifact", inputs[2]["retry_context"]["message"])
        self.assertEqual(inputs[2]["rejected_candidate"], wrong_runtime)
        self.assertEqual(docker.executions, ["deploy"])

    def test_development_reconciles_scanner_only_review_without_rebuilding(self):
        reviews = []
        candidate = copy.deepcopy(demo.EXAMPLES["development"])
        candidate["files"]["app.js"] += "\n// Negative fixture case: password: 'test'\n"

        def model(settings, key, persona, data, timeout):
            if not persona.startswith(PERSONAS["review"]):
                return json.dumps(candidate), (2, 2)
            reviews.append(data)
            self.assertEqual(data["candidate"]["files"], candidate["files"])
            self.assertEqual(data["evidence"]["credential_scan"]["matches"], 0)
            self.assertEqual(data["evidence"]["credential_scan"]["status"], "passed")
            if "review_correction" not in data:
                verdict = {"passed": False, "checks": ["Credential scanner"],
                           "feedback": "The scanner should flag a negative fixture case.", "rejection_basis": "credential_scan"}
            else:
                verdict = {"passed": True, "checks": ["Source and execution evidence"], "feedback": "Verified."}
            return json.dumps(verdict), (2, 2)

        docker = DockerFixture()
        lead = self.lead(docker, model=model, scan=lambda *_: [])
        project = lead.store.project("Credential review evidence", "")
        settings = provider_settings({"kind": "local", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        sid = lead.store.session(project["id"], "Build a local app.", settings)
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        artifact = lead.run_stage(session, lead.repo.checkout(session), "development",
                                  {"architecture": demo.EXAMPLES["architecture"]}, {}, False, None)
        self.assertEqual(artifact, candidate)
        self.assertEqual(len(reviews), 2)
        self.assertEqual(docker.executions, ["deploy"])
        self.assertTrue(lead.store.row("SELECT id FROM events WHERE session_id=? AND kind='review_evidence_conflict'", (sid,)))

    def test_public_demo_password_is_supplied_only_to_build_test_and_preview(self):
        fixture_env = f"{DEMO_PASSWORD_ENV}={DEMO_PASSWORD}"
        for role in ("release", "qa_browser", "preview"):
            args = Docker.args("container", "workspace", role, source=self.temporary.name)
            self.assertIn(fixture_env, args)
            self.assertIn("--network=none", args)
        self.assertNotIn(fixture_env, Docker.args("container", "workspace", "lead"))

    def test_planning_uses_configured_defaults_for_unsupported_sandbox_hints(self):
        lead = self.lead(DockerFixture())
        project = lead.store.project("Planning sizing fixture", "")
        sid = lead.store.session(project["id"], demo.PROMPT, provider_settings({"kind": "demo"}))
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        tree = lead.repo.checkout(session)
        sizes = {"design": "compact", "qa": "compact", "qa_browser": "tiny", "build": "compact"}

        with patch.dict(demo.EXAMPLES["lead"], {"sandbox_sizes": sizes}):
            plan = lead.run_stage(session, tree, "lead", {}, {}, True, None)

        self.assertEqual(plan["sandbox_sizes"], {"build": "compact"})
        self.assertEqual(session_profile("qa_browser", session["execution"], plan),
                         profile("qa_browser", session["execution"]))
        self.assertIsNotNone(lead.store.row("SELECT id FROM events WHERE session_id=? AND kind='sandbox_sizing_defaults'",
                                            (sid,)))
        gate = lead.store.row("SELECT state,details FROM gates WHERE session_id=? AND stage='lead'", (sid,))
        self.assertEqual((gate["state"], gate["details"]["attempt"]), ("passed", 1))

    def test_planning_omits_an_unsupplied_url_before_independent_review(self):
        reference = "https://docs.example.test/requirements"
        unknown = "https://staging.example.test/"
        calls = []

        def model(config, key, persona, data, timeout):
            self.assertIn("explicit operator approval", persona)
            failure = data["retry_context"]
            if "independent QA reviewer" in persona:
                calls.append("review")
                self.assertIsNone(failure)
                self.assertEqual(data["verified_evidence"]["execution"], "not run")
                self.assertNotIn(unknown, json.dumps(data["candidate"]))
                self.assertIn("target pending verification", json.dumps(data["candidate"]))
                return json.dumps({"passed": True, "checks": ["Only supplied references"], "feedback": "Accepted."}), (2, 2)
            calls.append("lead")
            draft = copy.deepcopy(demo.EXAMPLES["lead"])
            draft["stages"]["qa"] = (f"Assess the application at {unknown}; use {reference} as an approved reference.")
            return json.dumps(draft), (2, 2)

        docker = DockerFixture()
        lead = self.lead(docker, model=model)
        project = lead.store.project("Planning fixture", "")
        provider = provider_settings({"kind": "compatible", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        sid = lead.store.session(project["id"], f"Build a local app using the requirements at {reference}.", provider)
        session = lead.get(sid)
        session["execution"] = lead.execution_settings()
        tree = lead.repo.checkout(session)

        plan = lead.run_stage(session, tree, "lead", {}, {}, False, None)

        self.assertEqual(calls, ["lead", "review"])
        self.assertIn(reference, plan["stages"]["qa"])
        self.assertIn("target pending verification", plan["stages"]["qa"])
        self.assertNotIn(unknown, json.dumps(plan))
        self.assertIsNotNone(lead.store.row("SELECT id FROM events WHERE session_id=? AND kind='planning_urls_omitted'",
                                            (sid,)))
        self.assertEqual(docker.executions, [])

    def test_live_contract_rejects_a_gate_before_starting_next_stage(self):
        calls = []
        advisory_calls = []
        rejected = False
        checked_source = False

        def model(config, key, persona, data, timeout):
            nonlocal rejected, checked_source
            self.assertEqual(key, "test-provider-key-value")
            stage = data["stage"]
            if "read-only software delivery specialist" in persona:
                advisory_calls.append(stage)
                self.assertEqual(data["approved_summaries"].keys(), {"lead", "research"})
                self.assertNotIn("unrelated workspace note", repr(data))
                value = {"summary": "Bounded advice", "findings": ["Check network limits"],
                         "recommendations": ["Keep the app on loopback"]}
            elif "independent QA reviewer" in persona:
                if stage in ("development", "qa"):
                    self.assertIn("explicitly permits the public fixture password " + DEMO_PASSWORD, persona)
                if stage == "deploy":
                    self.assertIn("index.html", data["release_source"])
                    report = data["evidence"]["security_review"]
                    self.assertTrue(all(row["status"] == "fetched" for row in report["guidance"]))
                    self.assertIn("The QA gate already passed", persona)
                    self.assertEqual(data["verified_qa"]["state"], "passed")
                    self.assertEqual(len(data["verified_qa"]["browser_journeys"]), 4)
                    self.assertNotIn("retry_context", data)
                    self.assertFalse(data["local_demo_auth"])
                if stage == "architecture" and not rejected:
                    rejected = True
                    value = {"passed": False, "checks": ["API"], "feedback": "Clarify the isolation boundary."}
                else:
                    value = {"passed": True, "checks": ["Contract"], "feedback": "Accepted."}
            elif "Propose the next high-value evidence" in persona:
                value = {"done": bool(data["evidence"]), "urls": [] if data["evidence"] else [demo.SOURCE], "packages": []}
            elif stage == "development" and not checked_source:
                checked_source = True
                value = {"tool_call": {"name": "source_check", "draft": demo.EXAMPLES["development"]}}
            else:
                if stage == "deploy":
                    self.assertFalse(data["local_demo_auth"])
                    self.assertIn("Do not tell users to set it", persona)
                    self.assertEqual(data["verified_qa"]["state"], "passed")
                    self.assertIn("Accurately report all passed criteria", persona)
                value = copy.deepcopy(demo.EXAMPLES[stage])
                if stage == "lead":
                    self.assertNotIn("unrelated workspace note", repr(data))
                    value["specialists"] = [{"name": "Boundary check", "persona": "Review isolation", "stage": "architecture",
                                             "criterion": "AC1", "paths": [], "assignment": "Check the loopback boundary.",
                                             "deliverable": "One recommendation for the architecture author"}]
                if stage == "architecture":
                    self.assertEqual(data["specialist_evidence"][0]["report"]["summary"], "Bounded advice")
                    if data["retry_context"]:
                        self.assertEqual(data["rejected_candidate"]["summary"], demo.EXAMPLES["architecture"]["summary"])
                if stage == "development":
                    self.assertIn("app.js", data["tool_feedback"]["result"]["syntax_checked"])
                    self.assertNotIn("specialist_evidence", data)
                calls.append(stage)
            return json.dumps(release_verdict(data, value)), (13, 9)

        lead = self.lead(DockerFixture(), model=model, scan=lambda *_: [],
                         fetch=lambda *args: {"url": args[0], "excerpt": "Verified source fixture."})
        lead.configure({"kind": "compatible", "endpoint": "http://127.0.0.1:8181/v1",
                        "model": "fixture", "input_rate": 2, "output_rate": 4, "api_key": "test-provider-key-value"})
        project = lead.store.project("Workshop", "")
        unrelated = lead.store.project("Other Project", "")
        lead.store.remember(unrelated["id"], [("decision", "Workshop Fieldwork architecture", "unrelated workspace note")])
        sid = lead.launch(project["id"], demo.PROMPT)
        result = self.completed(lead, sid)
        self.assertEqual(result["state"], "completed", result["error"])
        self.assertEqual(calls, ["lead", "research", "architecture", "architecture", "design", "development", "qa", "deploy"])
        self.assertEqual(advisory_calls, ["architecture"])
        self.assertGreater(result["tokens"], 0)
        self.assertGreater(result["cost"], 0)
        self.assertNotIn("test-provider-key-value", repr(lead.store.rows("SELECT * FROM events")))
        self.assertEqual(result["gates"][-1]["details"]["evidence"]["security_review"]["mode"], "release")

    def test_cli_can_read_and_filter_a_completed_workspace(self):
        lead = self.lead(DockerFixture())
        project = lead.store.project("CLI fixture", "")
        sid = lead.launch(project["id"], "", sample=True)
        self.assertEqual(self.completed(lead, sid)["state"], "completed")
        common = [sys.executable, "-m", "aegis", "--data", self.temporary.name, "--json"]
        for arguments, check in [
            (["status", sid], lambda values: self.assertEqual(values["state"], "completed")),
            (["sessions", "--project", project["id"]], lambda values: self.assertEqual(values[0]["id"], sid)),
        ]:
            reply = subprocess.run([*common, *arguments], check=True, capture_output=True, text=True, cwd=ROOT)
            check(json.loads(reply.stdout))
        reply = subprocess.run([*common, "logs", sid, "--role", "development", "--stage", "development"],
                               check=True, capture_output=True, text=True, cwd=ROOT)
        events = [json.loads(line) for line in reply.stdout.splitlines()]
        self.assertEqual({item["role"] for item in events}, {"development"})
        self.assertTrue(any(item["tool"] == "role.source_check" for item in events))
        with self.assertRaisesRegex(ValueError, "outside this role"):
            invoke("design", "source_check", {})

    def test_memory_deduplicates_reinforces_and_keeps_proven_links(self):
        lead = self.lead(DockerFixture())
        store = lead.store
        first = store.project("One", "")
        second = store.project("Two", "")
        sid = store.session(first["id"], demo.PROMPT, {"kind": "demo"})
        store.update(sid, state="completed")
        store.remember(first["id"], [("decision", "Bounded retry", "Respect bounded retry and preserve diagnostic context.")])
        store.remember(second["id"], [("decision", "Same record", "respect  bounded retry and preserve diagnostic context.")])
        store.remember(second["id"], [("fix", "Retries", "Apply bounded retry and preserve diagnostic context after a failure.")],
                       problem="Timeout during verification")
        node = store.retrieve("bounded retry diagnostic")[0]["id"]
        for _ in range(2):
            store.remember(first["id"], [], [node], sid, "qa")
        self.assertEqual(store.memory_health()["applications"], 1)
        self.assertEqual(store.row("SELECT weight FROM memory_nodes WHERE id=?", (node,))["weight"], 2)
        self.assertGreater(store.dream()["synthesized"], 0)
        self.assertGreater(store.memory_health()["links"], 1)

    def test_failure_memory_is_scoped_to_its_originating_stage(self):
        lead = self.lead(DockerFixture())
        store = lead.store
        project = store.project("Stage scoped memory", "")
        problem_text = "The draft contains a URL absent from request and repository notes."
        store.remember(project["id"], [("fix", "lead recovered", "Keep the target pending verification.")],
                       problem=problem_text)
        lead_nodes = store.retrieve("draft URL request repository target", project=project["id"], stage="lead")
        research_nodes = store.retrieve("draft URL request repository target", project=project["id"], stage="research")
        self.assertEqual({node["kind"] for node in lead_nodes}, {"fix", "problem"})
        self.assertEqual(research_nodes, [])

        store.remember(project["id"], [("fix", "Research recovered", "Cite the verified documentation source and official URLs.")],
                       stage="research", problem="No verified documentation source was cited.")
        research_nodes = store.retrieve("verified documentation source cited official URLs", project=project["id"], stage="research")
        self.assertEqual({node["kind"] for node in research_nodes}, {"fix", "problem"})

    def test_concurrent_sessions_skip_a_project_already_using_a_worker(self):
        lead = self.lead(DockerFixture())
        lead.configure_execution({"sessions": 2})
        first = lead.store.project("Project one", "")
        second = lead.store.project("Project two", "")
        first_started, another_started, release = threading.Event(), threading.Event(), threading.Event()

        def run_fixture(session):
            if session["project_id"] == first["id"]:
                first_started.set()
                self.assertTrue(release.wait(5))
            else:
                another_started.set()
            lead.store.update(session["id"], state="completed")

        with patch.object(lead, "_run", side_effect=run_fixture):
            try:
                first_session = lead.launch(first["id"], "", sample=True)
                self.assertTrue(first_started.wait(3))
                queued = lead.launch(first["id"], "", sample=True)
                other = lead.launch(second["id"], "", sample=True)
                self.assertTrue(another_started.wait(3))
                self.assertEqual(lead.get(queued)["state"], "queued")
                lead.cancel(queued)
                self.assertEqual(lead.get(queued)["state"], "cancelled")
                self.assertEqual(self.completed(lead, other)["state"], "completed")
            finally:
                release.set()
            self.assertEqual(self.completed(lead, first_session)["state"], "completed")

    def test_parallel_reviews_both_have_to_pass_a_gate(self):
        docker = DockerFixture()
        barrier = threading.Barrier(2, timeout=5)
        lock = threading.Lock()
        votes = 0
        original = docker.role

        @contextmanager
        def role(name, workspace, role_name, timeout, *, resources=None):
            with original(name, workspace, role_name, timeout, resources=resources) as invoke:
                if role_name != "review":
                    yield invoke
                    return
                barrier.wait()

                def review(tool, arguments, remaining):
                    nonlocal votes
                    if tool == "submit":
                        with lock:
                            votes += 1
                            reject = votes == 1
                        if reject:
                            arguments = {"draft": {"passed": False, "checks": ["Criteria"], "feedback": "Revise the plan."}}
                    return invoke(tool, arguments, remaining)

                yield review

        docker.role = role
        lead = self.lead(docker)
        lead.configure_execution({"parallel_reviews": True, "limits": {"review": {"ram": 192}}})
        project = lead.store.project("Parallel review fixture", "")
        sid = lead.launch(project["id"], "", sample=True)
        result = self.completed(lead, sid)
        self.assertEqual(result["state"], "completed", result["error"])
        plan = result["gates"][0]
        self.assertEqual(plan["details"]["attempt"], 2)
        self.assertEqual({entry["focus"] for entry in plan["details"]["reviews"]}, {"Acceptance criteria", "Execution evidence"})
        self.assertEqual(votes, 16)
        self.assertTrue(all(agent["profile"]["ram"] == 192 for agent in result["agents"] if agent["role"] == "review"))

    def test_container_limits_and_reservations_keep_docker_flags_and_capacity(self):
        policy = execution_plan(execution_policy({"limits": {"qa_browser": {"cpu": 1.75, "ram": 896, "pids": 150}}}), None)
        resources = profile("qa_browser", policy)
        flags = Docker.args("test", "test", "qa_browser", resources=resources)
        for flag in ("--cpus=1.75", "--memory=896m", "--memory-swap=896m", "--pids-limit=150", "--shm-size=256m"):
            self.assertIn(flag, flags)
        self.assertNotIn("--shm-size=256m", Docker.args("test", "test", "qa"))
        with self.assertRaises(ValueError):
            execution_policy({"limits": {"qa_browser": {"privileged": True}}})
        capacity = ContainerCapacity()
        capacity.set_engine_capacity({"cpu": 2, "ram": 2048})
        waiting, acquired = threading.Event(), threading.Event()

        def other_task():
            with capacity.reserve([resources], lambda: 1, lambda _: waiting.set()):
                acquired.set()

        with capacity.reserve([resources], lambda: 1, lambda _: None):
            thread = threading.Thread(target=other_task)
            thread.start()
            self.assertTrue(waiting.wait(2))
            self.assertFalse(acquired.is_set())
            capacity.set_engine_capacity({"cpu": 4, "ram": 2048})
            self.assertTrue(acquired.wait(2))
        thread.join(2)
        self.assertTrue(acquired.is_set())
        self.assertEqual(capacity.used, (0, 0))

    def test_automatic_task_sizing_uses_engine_capacity_and_preserves_manual_fields(self):
        # Old settings included untouched reference values even when no limits were intentionally pinned.
        policy = execution_policy({"limits": {"qa_browser": {"cpu": 2, "ram": 1536, "pids": 180}}})
        self.assertEqual(policy["overrides"], {"qa_browser": {"pids": 180}})
        small = execution_plan(policy, {"cpu": 2, "ram": 2048})
        desktop = execution_plan(policy, {"cpu": 8, "ram": 3741})
        large = execution_plan(policy, {"cpu": 32, "ram": 32768})
        self.assertEqual(small["limits"]["qa_browser"], {"cpu": 0.75, "ram": 768, "pids": 180})
        self.assertEqual(desktop["limits"]["qa_browser"], {"cpu": 2, "ram": 1408, "pids": 180})
        self.assertEqual(large["limits"]["qa_browser"], {"cpu": 4, "ram": 3072, "pids": 180})
        self.assertEqual(small["limits"]["research"]["ram"], 96)
        self.assertEqual(execution_policy(large), policy)
        pinned = execution_policy({"overrides": {"qa_browser": {"ram": 1536}}})
        self.assertEqual(execution_plan(pinned, small["capacity"])["limits"]["qa_browser"]["ram"], 1536)

    def test_contract_guards_paths_dependencies_and_browser_targets(self):
        files = {**demo.FILES, "../escape": "content"}
        with self.assertRaises(ValueError):
            manifest(files)
        with self.assertRaises(ValueError):
            packages({"requirements.txt": "pkg>=1"})
        self.assertEqual(packages({"requirements.txt": "pkg==1.2.0"}), [("PyPI", "pkg", "1.2.0")])
        with self.assertRaises(ValueError):
            fetch_source("http://127.0.0.1/")
        with self.assertRaises(ValueError):
            provider_settings({"kind": "foundry", "model": "test", "endpoint": "https://example.com/openai/v1"})
        qa = copy.deepcopy(demo.EXAMPLES["qa"])
        qa["journeys"][0]["steps"][0]["path"] = "//example.com"
        with self.assertRaises(ValueError):
            validate("qa", qa)
        qa = copy.deepcopy(demo.EXAMPLES["qa"])
        qa["journeys"][0]["steps"].append({"action": "fps", "selector": "canvas[data-rendered='true']",
                                              "minimum_fps": 10, "duration_ms": 1000})
        validate("qa", qa)
        qa["journeys"][0]["steps"][0]["expect_content_type"] = "not-a-media-type"
        with self.assertRaisesRegex(ValueError, "Expected Content-Type"):
            validate("qa", qa)
        qa["journeys"][0]["steps"][0].pop("expect_content_type")
        qa["journeys"][0]["steps"][-1]["duration_ms"] = 6000
        with self.assertRaisesRegex(ValueError, "duration_ms"):
            validate("qa", qa)
        docker = Docker.args("test", "test", "qa_browser")
        for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--user=10001:10001", "--shm-size=256m"):
            self.assertIn(flag, docker)

    def test_qa_matrix_counts_fps_and_response_header_assertions(self):
        draft = {"summary": "Measure browser behavior", "checks": [{"criterion": "AC1", "evidence": "Verify the API."}],
                 "journeys": [{"name": "Inspect API and page", "steps": [
                     {"action": "goto", "path": "/api/data", "expect_content_type": "application/json"},
                     {"action": "visible", "selector": "body"},
                     {"action": "fps", "selector": "canvas"},
                 ]}]}
        result = invoke("qa", "test_matrix", {"draft": draft, "criteria": ["AC1"]})
        self.assertEqual(result["journeys"][0]["assertions"], 3)
