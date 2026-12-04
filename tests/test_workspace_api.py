import http.client
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import test_workspace
from aegis import cli
from aegis.engine import Lead
from aegis.server import WorkspaceServer, workspace_lock


class WorkspaceAPITest(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {
            key: value for key, value in os.environ.items()
            if not key.startswith(("AEGIS_", "PITCREW_", "OMNI_", "AI_GATEWAY_"))
        }, clear=True)
        self.enterContext(environment)
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.docker = test_workspace.DockerFixture()
        self.docker.engine_capacity = lambda: {"cpu": 4, "ram": 4096}
        self.lead = self.enterContext(closing(Lead(self.data, docker=self.docker)))
        self.server = self.enterContext(WorkspaceServer(("127.0.0.1", 0), self.lead))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.port = str(self.server.server_port)
        (self.data / ".control-port").write_text(self.port, encoding="ascii")
        self.remote = cli.RemoteWorkspace(int(self.port))

    def request(self, path, *, method="GET", data=None, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", int(self.port), timeout=5)) as client:
            client.request(method, path, data, headers=headers or {})
            with client.getresponse() as response:
                return response.status, response.headers, response.read()

    def post(self, path, value):
        return self.request(path, method="POST", data=json.dumps(value),
                            headers={"Content-Type": "application/json", "X-Aegis-Token": self.remote.token})

    def command(self, *args, code=0):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                cli.main(["--data", str(self.data), *args])
            except SystemExit as exc:
                self.assertEqual(exc.code, code, errors.getvalue())
            else:
                self.assertEqual(code, 0)
        return output.getvalue(), errors.getvalue()

    def test_assets_and_mutations_require_valid_local_requests(self):
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Aegis", body)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertEqual(self.request("/app.js", method="HEAD")[2], b"")
        self.assertEqual(self.request("/api/workspace", headers={"Host": "example.invalid"})[0], 403)
        self.assertEqual(self.request("/api/workspace", headers={"Sec-Fetch-Site": "same-site"})[0], 403)
        self.assertEqual(self.request("/api/workspace", headers={"Sec-Fetch-Site": "same-origin"})[0], 200)
        self.assertEqual(self.request("/api/projects", method="POST", data="{}")[0], 403)
        auth = {"X-Aegis-Token": self.remote.token}
        self.assertEqual(self.request("/api/projects", method="POST", data="{}",
                                      headers=auth | {"Origin": "https://example.invalid"})[0], 403)
        self.assertEqual(self.request("/api/projects", method="POST", data="{}", headers=auth)[0], 415)
        self.assertEqual(self.post("/api/projects", ["not an object"])[0], 400)
        self.assertEqual(self.post("/api/projects", {"name": ""})[0], 400)
        self.assertEqual(self.request("/unknown")[0], 404)
        self.assertEqual(self.post("/unknown", {})[0], 404)
        with workspace_lock(self.data), self.assertRaisesRegex(SystemExit, "already open"):
            with workspace_lock(self.data):
                self.fail("Two writers acquired the workspace lock")

    def test_local_project_imports_only_source_from_the_desktop_selection(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        folder = home / "Local project"
        folder.mkdir()
        (folder / "index.html").write_text("<h1>Local source</h1>\n", encoding="utf-8")
        (folder / ".env").write_text("Private settings", encoding="utf-8")
        (folder / "credentials.json").write_text("Private credentials", encoding="utf-8")
        (folder / "raw.bin").write_bytes(b"\x00\x03")
        (home / "outside.txt").write_text("Outside project", encoding="utf-8")
        (folder / "linked.txt").symlink_to(home / "outside.txt")
        (folder / "node_modules").mkdir()
        (folder / "node_modules" / "dependency.js").write_text("dependency", encoding="utf-8")

        with patch("aegis.server.shutil.which", return_value="/usr/bin/zenity"), patch(
            "aegis.server.subprocess.run", return_value=subprocess.CompletedProcess([], 0, str(folder) + "\n", "")
        ) as picker:
            status, _, body = self.post("/api/projects/select-folder", {})
        self.assertEqual(status, 200)
        self.assertIn("--directory", picker.call_args.args[0])
        selected = json.loads(body)
        self.assertEqual(selected["folder"], str(folder))
        self.assertEqual(self.post("/api/projects", {"name": "Unselected", "folder_selection": str(home)})[0], 400)

        project_data = {"name": "Local source", "folder_selection": selected["selection"]}
        self.assertEqual(self.post("/api/projects", project_data | {"github_url": "https://github.com/example/repo"})[0], 400)
        status, _, body = self.post("/api/projects", project_data)
        self.assertEqual(status, 201, body)
        project = json.loads(body)
        self.assertEqual(project["local_folder"], str(folder))
        imported = self.lead.repo.root / "projects" / project["id"] / "app"
        self.assertEqual(sorted(path.name for path in imported.iterdir()), ["index.html"])
        self.assertEqual((imported / "index.html").read_bytes(), (folder / "index.html").read_bytes())
        self.assertEqual(self.post("/api/projects", project_data)[0], 400)

        empty = home / "New folder"
        empty.mkdir()
        with patch("aegis.server.pick_project_folder", side_effect=[None, empty]):
            self.assertIsNone(json.loads(self.post("/api/projects/select-folder", {})[2])["folder"])
            selected = json.loads(self.post("/api/projects/select-folder", {})[2])
        status, _, body = self.post("/api/projects", {"name": "New folder", "folder_selection": selected["selection"]})
        self.assertEqual(status, 201, body)
        self.assertEqual(json.loads(body)["local_folder"], str(empty))
        self.assertEqual(list(empty.iterdir()), [])

    def test_saved_build_draft_preserves_the_parent_and_does_not_launch(self):
        project = self.remote.create("Follow-up fixture")
        original = "Assess a separate hosted project once target evidence is available."
        sid = self.lead.store.session(project["id"], original, {"kind": "demo"})
        self.lead.store.update(sid, state="blocked", stage="qa")
        second = self.lead.store.session(project["id"], "Separate session.", {"kind": "demo"})
        endpoint = f"/api/sessions/{sid}/build-draft"
        starter = self.remote.request(endpoint)["prompt"]
        self.assertIn("local deliverable", starter)
        self.assertNotIn(original, starter)

        self.assertEqual(self.post(endpoint, {"prompt": ""})[0], 400)
        self.assertEqual(self.post(endpoint, {"prompt": " " * 16_001})[0], 400)
        brief = "Build a local planner with a task board and verify it in the browser."
        self.assertEqual(self.post(endpoint, {"prompt": " " + brief + " "})[0], 200)
        reopened = cli.RemoteWorkspace(int(self.port))
        self.assertEqual(reopened.request(endpoint), {"prompt": brief})
        self.assertEqual(reopened.request(f"/api/sessions/{second}/build-draft")["prompt"], starter)
        self.assertEqual(self.request("/api/sessions/ffffffffffffffff/build-draft")[0], 400)

        self.assertEqual(self.lead.get(sid)["prompt"], original)
        self.assertEqual(self.lead.get(sid)["state"], "blocked")
        sessions = reopened.sessions(project["id"])
        self.assertEqual({session["id"] for session in sessions}, {sid, second})
        self.assertEqual(self.docker.executions, [])

    def test_remote_cli_runs_a_session_and_reads_its_attempts_and_build(self):
        project = json.loads(self.command("new-project", "Practice", "--json")[0])
        self.assertIn("Practice", self.command("projects")[0])
        endpoint = f"/api/projects/{project['id']}/sessions"
        self.assertEqual(self.post(endpoint, {"sample": True, "verify_build": "yes"})[0], 400)
        sid = json.loads(self.command("run", "--demo", "--verify-build", "--detach", "--project", "Practice", "--json")[0])["id"]
        result = test_workspace.WorkspaceTest.completed(self.lead, sid)
        self.assertEqual(result["state"], "completed", result["error"])
        self.assertTrue(result["verify_build"])
        self.assertIn("Built deliverable", self.command("status", sid)[0])
        path = f"/api/sessions/{sid}"
        attempt = result["agents"][0]["id"]
        agent_url = f"{path}/agents/{attempt}"
        self.assertEqual(self.remote.request(agent_url + "?metadata=1")["agent"]["role"], "lead")
        self.assertTrue(self.remote.request(agent_url + "?after=0")["events"])
        self.assertEqual(self.request(f"{path}/agents/{'f' * 16}")[0], 404)
        self.assertEqual(self.request(f"{path}/telemetry?role=unknown")[0], 400)
        self.assertEqual(self.request(f"{path}/telemetry?before=2&after=1")[0], 400)
        self.assertEqual(self.request(f"{path}/telemetry?event=999999")[0], 404)
        event = self.remote.events(sid, role="lead")["events"][0]
        self.assertIn(f"{event['id']}", self.command("logs", sid, "--event", str(event["id"]))[0])
        self.assertIn("lead", self.command("logs", sid, "--role", "lead")[0].lower())
        self.assertIn(sid, self.command("status", sid)[0])
        self.assertIn(sid, self.command("sessions", "--project", project["id"])[0])
        status, headers, body = self.request(f"{path}/build")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/zip")
        self.assertTrue(body.startswith(b"PK"))
        self.assertIn("Preview stopped", self.command("preview", sid, "--stop")[0])
        self.assertIn("http://127.0.0.1", self.command("preview", sid)[0])
        self.assertEqual(self.post(f"{path}/publish", {})[0], 400)
        question = self.remote.chat(sid, "Is the session complete?")
        self.lead.chats.submit(lambda: None).result(timeout=5)
        self.assertIn("completed", self.remote.chat_reply(sid, question)["text"])

    def test_lead_chat_routes_retry_and_explicit_build_requests_into_workflows(self):
        project = self.remote.create("Chat actions")
        self.lead.configure({"kind": "compatible", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"})
        provider = self.lead.store.setting("provider")
        sid = self.lead.store.session(project["id"], "Did you build the backend for this app?", provider,
                                      verify_build=True)
        self.lead.store.update(sid, state="failed", stage="lead")

        with patch.object(self.lead.chats, "submit") as chat:
            for message in ("Why did it fail?", "Update me on the status"):
                status, _, body = self.post(f"/api/sessions/{sid}/messages", {"text": message})
                self.assertEqual(status, 202)
                self.assertNotIn("followup_session_id", json.loads(body))
        self.assertEqual(chat.call_count, 2)
        self.assertEqual(len(self.remote.sessions(project["id"])), 1)

        with patch.object(self.lead, "submit") as submit:
            status, _, body = self.post(f"/api/sessions/{sid}/messages", {"text": "Try again"})
        self.assertEqual(status, 202)
        retry = json.loads(body)
        self.assertTrue(retry["queued"])
        self.assertEqual(self.lead.get(sid)["state"], "queued")
        self.assertEqual(self.remote.chat_reply(sid, retry["message_id"])["text"],
                         "Session queued to resume from its last approved stage.")
        submit.assert_called_once_with(sid)

        self.lead.store.update(sid, state="failed")
        with patch.object(self.lead, "submit") as submit:
            status, _, body = self.post(f"/api/sessions/{sid}/messages", {"text": "Build it now"})
        self.assertEqual(status, 202)
        followup = json.loads(body)["followup_session_id"]
        self.assertRegex(followup, r"^[0-9a-f]{16}$")
        created = self.lead.get(followup)
        self.assertEqual(created["state"], "queued")
        self.assertTrue(created["verify_build"])
        self.assertIn("Did you build the backend", created["prompt"])
        self.assertIn("Build it now", created["prompt"])
        self.assertIn(followup[:8], self.remote.chat_reply(sid, json.loads(body)["message_id"])["text"])
        submit.assert_called_once_with(followup)

    def test_workspace_settings_and_queued_session_controls(self):
        project = self.remote.create("Controls")
        lead = self.lead
        data = {"kind": "compatible", "endpoint": "http://127.0.0.1:8181/v1", "model": "fixture"}
        with patch.object(lead, "model", return_value=("OK", (0, 0))):
            self.assertEqual(self.remote.configure(data)["model"], "fixture")
            self.assertIn("fixture", self.command("provider-test")[0])
        with patch("aegis.engine.list_provider_models", return_value={"models": [{"id": "fixture"}]}):
            self.assertEqual(self.command("models")[0].strip(), "fixture")
        self.assertIn("removed", self.command("credential", "forget")[0])
        policy = self.data / "limits.json"
        policy.write_text(json.dumps({"sessions": 2, "parallel_reviews": True, "adaptive_sessions": True,
                                      "deep_research": True}), encoding="utf-8")
        setup, _ = self.command("execution", "--apply", str(policy))
        self.assertIn("Concurrent sessions  2", setup)
        self.assertIn("Adaptive concurrency  On", setup)
        self.assertIn("Deep Research  On", setup)
        self.assertIn("reserved", json.loads(self.command("execution", "--pressure")[0]))
        self.assertIn("Docker", self.command("doctor", "--full", "--local-only")[0])
        self.assertEqual(self.request("/api/doctor")[0], 200)
        self.assertIn("No Skills", self.command("extensions", "--check")[0])
        self.assertIn("callback", self.remote.request("/api/extensions/config"))
        self.assertEqual(self.post("/api/extensions/config", {"text": "", "base": ""})[0], 200)
        skill = {"files": {"SKILL.md": "---\nname: checks\ndescription: Checks\n---\nConfirm focus order."},
                 "roles": ["research"]}
        self.assertEqual(self.post("/api/extensions/skill", skill)[0], 200)
        self.assertIn("SKILL.md", self.remote.request("/api/extensions/skill?name=checks")["files"])
        self.assertIn("playbooks", self.remote.request(f"/api/memory/playbooks?project={project['id']}"))
        self.assertIn("records", self.remote.request("/api/memory/records?q=checks"))
        self.assertEqual(self.post("/api/memory/dream", {})[0], 200)
        self.assertTrue(self.remote.request("/api/memory/history")["history"])
        with patch.object(lead, "dispatch_sessions"):
            sid = self.remote.run(project["id"], "Review the board", False)
            status, _, message = self.post(f"/api/sessions/{sid}/messages", {"text": "Keep the existing labels", "handoff": True})
            self.assertEqual(status, 202)
            question = json.loads(message)["message_id"]
            self.assertIn("next handoff", self.remote.chat_reply(sid, question)["text"])
            self.assertEqual(lead.operator_notes(sid), ["Keep the existing labels"])
            self.assertEqual(self.post("/api/memory/dream", {})[0], 409)
            self.assertEqual(self.request(f"/api/sessions/{sid}/build")[0], 404)
            self.assertIn("Cancellation requested", self.command("cancel", sid)[0])
            self.assertEqual(self.remote.status(sid)["state"], "cancelled")
            self.assertEqual(json.loads(self.command("retry", sid, "--detach", "--json")[0])["id"], sid)
            self.assertEqual(self.remote.status(sid)["state"], "queued")
            self.assertEqual(self.remote.sessions(project["id"])[0]["id"], sid)

    def test_raceday_budget_is_editable_in_api_and_cli(self):
        project = self.remote.create("Budgeted Board")["id"]
        path = f"/api/projects/{project}/budget"
        self.assertIsNone(self.remote.request(path)["budget_usd"])
        self.assertEqual(self.post(path, {"budget_usd": -1})[0], 400)
        self.assertEqual(self.post(path, {"budget_usd": 1.123})[0], 400)
        self.assertEqual(self.post(path, {})[0], 400)
        saved = json.loads(self.command("budget", "--project", "Budgeted Board", "--limit", "12.25", "--json")[0])
        self.assertEqual(saved["remaining_usd"], 12.25)
        self.assertEqual(self.remote.request(f"/api/projects/{project}/sessions")["budget"], saved)
        self.assertEqual(self.post(path, {"budget_usd": 0})[0], 200)
        self.assertIn("Budget reached", self.command("budget", "--project", project)[0])
        self.assertIn("Unset", self.command("budget", "--project", project, "--clear")[0])
