import base64
import http.client
import inspect
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from containers import runtime
from aegis.sandbox import Docker, Preview, RoleChannel, run_command

ROOT = Path(__file__).resolve().parents[1]


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "input"
        self.source.mkdir()
        self.work = self.root / "work"
        self.enterContext(patch.multiple(runtime, SOURCE=self.source, WORK=self.work,
                                         VENV_PYTHON=self.root / "venv" / "bin" / "python"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def source_files(self, configuration, files):
        (self.source / "harness.json").write_text(json.dumps(configuration), encoding="utf-8")
        for name, content in files.items():
            (self.source / name).write_text(content, encoding="utf-8")
        return runtime.prepare()

    def test_python_artifact_builds_and_runs_its_own_tests(self):
        config = self.source_files({"runtime": "python", "mode": "artifact", "entry": "app.py"}, {
            "app.py": "def title():\n    return 'Fieldwork'\n\nif __name__ == '__main__':\n    print(title())\n",
            "test_app.py": "import unittest\nfrom app import title\n\nclass TestTitle(unittest.TestCase):\n"
                           "    def test_title(self):\n        self.assertEqual(title(), 'Fieldwork')\n",
        })
        runtime.qa(config)
        self.assertIn("All execution checks passed", self.output.getvalue())
        suite = self.work / "tests"
        suite.mkdir()
        (self.work / "test_app.py").rename(suite / "test_app.py")
        runtime.qa(config)
        (suite / "test_app.py").unlink()
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            runtime.qa(config)
        self.assertEqual(raised.exception.returncode, 2)

    def test_node_artifact_builds_and_runs_its_own_tests(self):
        config = self.source_files({"runtime": "node", "mode": "artifact", "entry": "app.cjs"}, {
            "app.cjs": "exports.total = (values) => values.reduce((sum, value) => sum + value, 0);\n",
            "app.test.cjs": "const test = require('node:test');\n"
                            "const assert = require('node:assert/strict');\n"
                            "const { total } = require('./app.cjs');\n"
                            "test('totals', () => assert.equal(total([2, 3]), 5));\n",
        })
        runtime.qa(config)
        self.assertIn("All execution checks passed", self.output.getvalue())

    def test_browser_checks_assert_page_behavior_for_a_web_build(self):
        config = self.source_files({"runtime": "static", "mode": "web"}, {
            "index.html": "<html><title>Fieldwork</title><h1>Make a plan</h1></html>",
            "app.js": "document.title = 'Fieldwork';",
        })
        with socket.socket() as port_socket:
            port_socket.bind(("127.0.0.1", 0))
            port = port_socket.getsockname()[1]
        suite = [{"name": "Add a task", "steps": [
            {"action": "goto", "path": "/", "expect_content_type": "text/html"},
            {"action": "title", "value": "Fieldwork"},
            {"action": "visible", "selector": "h1"}, {"action": "text", "selector": "h1", "value": "Make a plan"},
            {"action": "fps", "selector": "canvas[data-rendered='true']", "minimum_fps": 10, "duration_ms": 1000},
            {"action": "fill", "selector": "input", "value": "Pack"}, {"action": "click", "selector": "button"},
        ]}]
        checks = self.root / "journeys.json"
        checks.write_text(json.dumps(suite), encoding="utf-8")
        page, locator, context, browser, playwright, expect = (Mock() for _ in range(6))
        page.locator.return_value = locator
        context.new_page.return_value = page
        browser.new_context.return_value = context
        playwright.chromium.launch.return_value = browser
        browser.version = "134.0"
        page.goto.return_value = SimpleNamespace(ok=True, status=200, url=f"http://127.0.0.1:{port}/",
                                                 headers={"content-type": "text/html; charset=utf-8"})
        page.title.return_value = "Fieldwork"
        locator.text_content.return_value = "Make a plan"
        page.evaluate.return_value = {"method": "requestAnimationFrame interval sample", "frame_count": 59,
                                      "elapsed_ms": 1000.2, "fps": 58.79, "median_frame_ms": 16.7,
                                      "p95_frame_ms": 17.1, "max_frame_ms": 18.0}
        session = MagicMock()
        session.__enter__.return_value = playwright
        api = SimpleNamespace(expect=expect, sync_playwright=lambda: session)
        origin = f"http://127.0.0.1:{port}"
        original_path = runtime.Path
        with (patch.multiple(runtime, PORT=port, ORIGIN=origin), patch.dict(sys.modules, {"playwright.sync_api": api}),
              patch.object(runtime, "Path", side_effect=lambda name: checks if name == "/checks/journeys.json" else original_path(name)),
              patch.object(runtime, "command", wraps=runtime.command) as launch):
            runtime.qa(config)
        launch.assert_called_once_with(config)
        page.goto.assert_called_once_with(origin + "/", wait_until="domcontentloaded", timeout=9000)
        expect.return_value.to_have_title.assert_called_once_with("Fieldwork")
        self.assertEqual(expect.return_value.to_be_visible.call_count, 2)
        expect.return_value.to_contain_text.assert_called_once_with("Make a plan")
        response_handler = next(call.args[1] for call in page.on.call_args_list if call.args[0] == "response")
        self.assertTrue(inspect.isfunction(response_handler))
        page.evaluate.assert_called_once_with(runtime.FPS_SAMPLE, 1000)
        locator.fill.assert_called_once_with("Pack")
        locator.click.assert_called_once()
        browser.close.assert_called_once()
        output = self.output.getvalue()
        self.assertIn('Chromium version: 134.0', output)
        self.assertIn('Browser step passed: {"action": "goto", "path": "/", "http_status": 200, "content_type":', output)
        self.assertIn('"content_type": "text/html; charset=utf-8"', output)
        self.assertIn('"text": "Make a plan"', output)
        self.assertIn('"action": "fps"', output)
        self.assertIn('"fps": 58.79', output)
        self.assertIn('"minimum_fps": 10', output)
        self.assertIn('Application safety audit: {"files_scanned": ["app.js", "index.html"], "shell_calls": [], "eval_calls": [], "passed": true}', output)
        self.assertIn('Browser network audit: {"local_requests": [], "external_requests_blocked": 0, "external_fetches": 0}', output)
        self.assertIn('Browser diagnostics: {"uncaught_errors": 0, "console_errors": 0, "messages": []}', output)

    def test_navigation_records_and_asserts_content_type(self):
        response = SimpleNamespace(url="http://127.0.0.1:8080/api/assets", status=200,
                                   headers={"content-type": "application/json; charset=utf-8"})
        self.assertEqual(runtime.goto_observation(response, {"expect_content_type": "application/json"}), {
            "path": "/api/assets", "http_status": 200, "content_type": "application/json; charset=utf-8",
        })
        response.headers = {"content-type": "text/plain"}
        with self.assertRaisesRegex(RuntimeError, "Expected Content-Type application/json"):
            runtime.goto_observation(response, {"expect_content_type": "application/json"})
        self.assertIn('Browser step failed: {"action": "goto"', self.output.getvalue())

    def test_api_response_summary_records_json_shape_and_safe_fields(self):
        response = SimpleNamespace(url="http://127.0.0.1:8080/api/vote", status=200,
                                   ok=True,
                                   headers={"content-type": "application/json; charset=utf-8"},
                                   request=SimpleNamespace(method="POST"),
                                   body=lambda: b'{"id":"pioneer","name":"Pioneer","score":11,'
                                                b'"metadata":{"kind":"Research assistant"}}')
        self.assertEqual(runtime.api_response_observation(response), {
            "method": "POST", "path": "/api/vote", "http_status": 200,
            "content_type": "application/json; charset=utf-8", "json_type": "object",
            "json_keys": ["id", "metadata", "name", "score"], "metadata_keys": ["kind"],
            "id": "pioneer", "name": "Pioneer", "score": 11,
        })

    def test_network_policy_allows_only_local_requests(self):
        local, external = [], []
        allowed = Mock()
        allowed.request = SimpleNamespace(url="http://127.0.0.1:8080/api/assets", method="GET")
        runtime.restrict_network(allowed, local, external)
        blocked = Mock()
        blocked.request = SimpleNamespace(url="https://example.invalid/image.png", method="GET")
        runtime.restrict_network(blocked, local, external)
        self.assertEqual(local, [{"method": "GET", "path": "/api/assets"}])
        self.assertEqual(external, ["example.invalid"])
        allowed.continue_.assert_called_once()
        blocked.abort.assert_called_once()

    def test_application_safety_audit_reports_shell_and_eval_calls(self):
        self.work.mkdir()
        (self.work / "server.py").write_text("import os\nos.system('unsafe')\neval('1 + 1')\n", encoding="utf-8")
        report = runtime.application_safety_audit()
        self.assertFalse(report["passed"])
        self.assertEqual([item["call"] for item in report["shell_calls"]], ["system"])
        self.assertEqual([item["call"] for item in report["eval_calls"]], ["eval"])
        self.assertIn('"passed": false', self.output.getvalue())

    def test_fps_check_reports_failure_below_threshold(self):
        page = Mock()
        locator = Mock()
        page.locator.return_value = locator
        page.evaluate.return_value = {"method": "requestAnimationFrame interval sample", "frame_count": 8,
                                     "elapsed_ms": 1000, "fps": 8.0, "median_frame_ms": 125,
                                     "p95_frame_ms": 130, "max_frame_ms": 130}
        step = {"selector": "canvas[data-rendered='true']", "minimum_fps": 10, "duration_ms": 1000}
        with self.assertRaisesRegex(RuntimeError, "Measured FPS 8.0 is below the required 10"):
            runtime.fps_observation(page, step, lambda _: Mock())
        self.assertIn('Browser step failed: {"action": "fps"', self.output.getvalue())

    def test_relay_preserves_allowed_headers_and_bounds_response(self):
        request = {"method": "POST", "path": "/tasks", "headers": {"Content-Type": "text/plain"},
                   "body": base64.b64encode(b"task").decode()}
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 201
        response.read.return_value = b"created"
        response.getheaders.return_value = [("Content-Type", "text/plain"), ("Set-Cookie", "ignored=true")]
        with patch.object(runtime.http.client, "HTTPConnection", return_value=connection):
            with patch.object(sys, "stdin", io.StringIO(json.dumps(request))):
                runtime.relay()
            self.assertEqual(json.loads(self.output.getvalue()), {
                "status": 201, "headers": [["Content-Type", "text/plain"]], "body": "Y3JlYXRlZA==",
            })
            connection.request.assert_called_once_with("POST", "/tasks", b"task", headers=request["headers"])
            with patch.object(sys, "stdin", io.StringIO(json.dumps(request))), patch.object(runtime, "LIMIT", 2):
                with self.assertRaisesRegex(RuntimeError, "exceeded size limit"):
                    runtime.relay()
        self.assertEqual(connection.close.call_count, 2)

    def test_browser_journeys_print_diagnostics_even_when_step_fails(self):
        page, locator, context, browser, playwright = (Mock() for _ in range(5))
        handlers = {}
        page.locator.return_value = locator
        page.on.side_effect = lambda name, fn: handlers.__setitem__(name, fn)
        context.new_page.return_value = page
        browser.new_context.return_value = context
        playwright.chromium.launch.return_value = browser
        browser.version = "134.0"
        page.goto.return_value = SimpleNamespace(ok=True, status=200, url="http://127.0.0.1:8080/",
                                                 headers={"content-type": "text/html"})

        def fail_expect(_target):
            handlers["console"](SimpleNamespace(type="error", text="EventSource MIME type mismatch"))
            checker = Mock()
            checker.to_contain_text.side_effect = AssertionError("Expected Live")
            return checker

        session = MagicMock()
        session.__enter__.return_value = playwright
        api = SimpleNamespace(expect=fail_expect, sync_playwright=lambda: session)
        journeys = [{"name": "Fails", "steps": [
            {"action": "goto", "path": "/"},
            {"action": "text", "selector": "#connection", "value": "Live"},
        ]}]
        with patch.dict(sys.modules, {"playwright.sync_api": api}):
            with self.assertRaises(AssertionError):
                runtime.browser_journeys(journeys)
        browser.close.assert_called_once_with()
        output = self.output.getvalue()
        self.assertIn("Browser network audit:", output)
        self.assertIn('Browser diagnostics: {"uncaught_errors": 0, "console_errors": 1, '
                      '"messages": ["EventSource MIME type mismatch"]}', output)


class DockerTransportTest(unittest.TestCase):
    def test_worker_transport_validates_messages_and_closes_container(self):
        docker = Docker()
        popen = subprocess.Popen

        def launch_worker(command, **kwargs):
            self.assertIn("--network=none", command)
            self.assertIn("--read-only", command)
            return popen([sys.executable, str(ROOT / "containers" / "role.py"), "specialist"],
                         env={**os.environ, "PYTHONPATH": str(ROOT)}, **kwargs)

        valid = {"summary": "Check tab order", "findings": ["Focus should follow layout"],
                 "recommendations": ["Add a keyboard journey"]}
        with patch("aegis.sandbox.subprocess.Popen", side_effect=launch_worker), patch.object(docker, "remove") as remove:
            with docker.role("crew-worker", "workspace", "specialist", 5) as invoke:
                self.assertEqual(invoke("submit", {"draft": valid}, 5), valid)
                with self.assertRaisesRegex(ValueError, "submit"):
                    invoke("submit", {"draft": {}}, 5)
        remove.assert_called_once_with("crew-worker")

    def test_execution_collects_logs_and_cleans_failed_processes(self):
        docker = Docker()
        popen = subprocess.Popen
        # These children stand in for Docker and never execute application code.
        environment = {key: value for key, value in os.environ.items() if not key.startswith("COVERAGE_")}
        output = []
        with tempfile.TemporaryDirectory() as source, patch.object(docker, "remove") as remove:
            for program, error in (("print('build output')", None),
                                   ("print('failed output'); raise SystemExit(4)", RuntimeError),
                                   ("import time; time.sleep(5)", TimeoutError)):
                with self.subTest(program=program), patch("aegis.sandbox.subprocess.Popen",
                        side_effect=lambda command, **kwargs: popen([sys.executable, "-c", program],
                                                                     env=environment, **kwargs)):
                    arguments = ("crew-build", "workspace", "deploy", source, None, 3 if error != TimeoutError else 0.1,
                                 output.append)
                    if error:
                        with self.assertRaises(error):
                            docker.execute(*arguments)
                    else:
                        self.assertEqual(docker.execute(*arguments), {"execution": "build", "exitCode": 0})
        self.assertEqual([entry.splitlines()[-1] for entry in output], ["build output", "failed output"])
        self.assertEqual(remove.call_count, 3)

    def test_preview_forwards_only_local_requests_and_rewrites_redirects(self):
        docker = Docker()
        fixture = {"status": 200, "body": "RmllbGR3b3Jr", "headers": [["Content-Type", "text/plain"],
                                                                   ["Set-Cookie", "preview=fixture"], ["X-From-App", "fixture"]]}
        redirect = {"status": 302, "body": "", "headers": [["Location", "http://127.0.0.1:8080/board?view=tasks"],
                                                             ["X-Bad", "header\nvalue"]]}
        external = {"status": 302, "body": "", "headers": [["Location", "https://example.invalid/"]]}

        def docker_command(args, **kwargs):
            payload = kwargs.get("data")
            if not payload:
                return SimpleNamespace(stdout=b"")
            request = json.loads(payload)
            replies = {"/": fixture, "/redirect": redirect, "/other": external}
            return SimpleNamespace(stdout=json.dumps(replies.get(request["path"], {})).encode())

        with tempfile.TemporaryDirectory() as source, patch("aegis.sandbox.run_command", side_effect=docker_command) as command:
            preview = self.enterContext(closing(docker.preview("crew-preview", "workspace", source, lifetime=30)))
            with closing(http.client.HTTPConnection("127.0.0.1", preview.server.server_port, timeout=3)) as client:
                for method, path, headers, status, body in (
                    ("GET", "/", {}, 200, b"Fieldwork"), ("HEAD", "/", {}, 200, b""),
                    ("GET", "/redirect", {}, 302, b""), ("GET", "/other", {}, 302, b""),
                    ("GET", "/", {"Host": "example.invalid"}, 403, None),
                    ("GET", "/", {"Origin": "https://example.invalid"}, 403, None),
                    ("GET", "/", {"Service-Worker": "script"}, 403, None),
                    ("GET", "/missing", {}, 502, None),
                ):
                    with self.subTest(method=method, path=path, headers=headers):
                        client.request(method, path, headers=headers)
                        with client.getresponse() as response:
                            self.assertEqual(response.status, status)
                            data = response.read()
                            if body is not None:
                                self.assertEqual(data, body)
                            if status == 200:
                                self.assertEqual(response.getheader("Cross-Origin-Opener-Policy"), "same-origin")
                                self.assertIsNone(response.getheader("Set-Cookie"))
                                self.assertIsNone(response.getheader("X-From-App"))
                            if path == "/redirect":
                                self.assertEqual(response.getheader("Location"), "/board?view=tasks")
                                self.assertIsNone(response.getheader("X-Bad"))
                            elif path == "/other":
                                self.assertIsNone(response.getheader("Location"))
            preview.close()
            preview.close()
            self.assertTrue(preview.closed.is_set())
            self.assertEqual(command.call_args.args[0][:3], ["docker", "rm", "-f"])

    def test_pipe_response_limits_and_docker_command_errors(self):
        with subprocess.Popen([sys.executable, "-c", "print('long response')"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            channel = RoleChannel(child, limit=4)
            with self.assertRaisesRegex(ValueError, "request exceeded"):
                channel.write(b"12345", time.monotonic() + 2)
            with self.assertRaisesRegex(ValueError, "response exceeded"):
                channel.read(time.monotonic() + 2)
        with self.assertRaisesRegex(RuntimeError, "failed"):
            run_command([sys.executable, "-c", "raise SystemExit(4)"])
        with self.assertRaises(TimeoutError):
            run_command([sys.executable, "-c", "import time; time.sleep(2)"], timeout=0.1)

    def test_preview_close_and_web_app_cleanup_on_errors(self):
        removed = []
        closed = []
        preview = Preview.__new__(Preview)
        preview.name = "preview-cleanup"
        preview.closed = threading.Event()
        preview.timer = Mock()
        preview.server = Mock()
        preview.server.shutdown.side_effect = RuntimeError("shutdown stuck")
        preview.docker = Mock()
        preview.docker.remove.side_effect = removed.append
        preview.on_close = closed.append
        preview.close()
        self.assertEqual(removed, ["preview-cleanup"])
        self.assertEqual(closed, [preview])

        app = Mock()
        app.__enter__ = Mock(return_value=app)
        app.__exit__ = Mock(return_value=False)
        app.wait.side_effect = [subprocess.TimeoutExpired("app", 3), 0]
        response = Mock(status=200)
        conn = Mock()
        conn.getresponse.return_value = response
        with patch("containers.runtime.subprocess.Popen", return_value=app), \
                patch("containers.runtime.wait_app"), \
                patch("containers.runtime.http.client.HTTPConnection", return_value=conn):
            with runtime.web_app({"runtime": "static", "mode": "web"}):
                pass
        app.terminate.assert_called_once_with()
        app.kill.assert_called_once_with()
