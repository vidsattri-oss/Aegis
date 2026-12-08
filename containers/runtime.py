"""Trusted build, test and preview entry points for generated source trees."""
import base64
import ast
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

SOURCE = Path("/input")
WORK = Path("/work/app")
PORT = 8080
VENV_PYTHON = Path("/work/venv/bin/python")
ORIGIN = f"http://127.0.0.1:{PORT}"
LIMIT = 8_000_000
FPS_SAMPLE = """async durationMs => {
  const intervals = [];
  const startedAt = performance.now();
  let previous = null;
  await new Promise(resolve => {
    const frame = now => {
      if (previous !== null) intervals.push(now - previous);
      previous = now;
      if (now - startedAt >= durationMs) resolve();
      else requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  });
  const elapsedMs = performance.now() - startedAt;
  const sorted = intervals.slice().sort((a, b) => a - b);
  const percentile = p => sorted.length ? sorted[Math.min(sorted.length - 1, Math.ceil(p * sorted.length) - 1)] : null;
  const median = percentile(0.5);
  const p95 = percentile(0.95);
  return {
    method: "requestAnimationFrame interval sample",
    frame_count: intervals.length,
    elapsed_ms: Math.round(elapsedMs * 100) / 100,
    fps: Math.round(intervals.length * 100000 / elapsedMs) / 100,
    median_frame_ms: median === null ? null : Math.round(median * 100) / 100,
    p95_frame_ms: p95 === null ? null : Math.round(p95 * 100) / 100,
    max_frame_ms: Math.round((sorted.at(-1) || 0) * 100) / 100
  };
}"""


def run(args, timeout=120):
    print("Running " + " ".join(str(arg) for arg in args), flush=True)
    subprocess.run(args, cwd=WORK, check=True, timeout=timeout, stdin=subprocess.DEVNULL)


def prepare():
    shutil.copytree(SOURCE, WORK)
    config = json.loads((WORK / "harness.json").read_text())
    if config["runtime"] == "python" and (WORK / "requirements.txt").is_file():
        if (WORK / "requirements.txt").read_text().strip():
            run([sys.executable, "-m", "venv", "/work/venv"])
            run([str(VENV_PYTHON), "-m", "pip", "install", "--no-index", "--only-binary=:all:",
                 "--no-deps", "--find-links=/wheels", "-r", "requirements.txt"])
            run([str(VENV_PYTHON), "-m", "pip", "check"])
    if config["runtime"] == "node" and (WORK / "package-lock.json").is_file():
        if Path("/npm-input").is_dir():
            shutil.copytree("/npm-input", "/work/npm")
        run(["npm", "ci", "--offline", "--ignore-scripts", "--no-audit", "--no-fund", "--cache=/work/npm",
             "--userconfig=/dev/null", "--globalconfig=/dev/null"])
    return config


def app_python():
    return str(VENV_PYTHON) if VENV_PYTHON.is_file() else sys.executable


def command(config):
    if config["runtime"] == "static":
        return [sys.executable, "-m", "http.server", str(PORT), "--bind", "127.0.0.1", "--directory", str(WORK)]
    return [app_python() if config["runtime"] == "python" else "node", config["entry"]]


def start_arguments():
    return {"cwd": WORK, "env": dict(os.environ, PORT=str(PORT), HOST="127.0.0.1"),
            "stdin": subprocess.DEVNULL}


def wait_app(app):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if app and app.poll() is not None:
            raise RuntimeError(f"Application exited ({app.returncode}) before becoming ready")
        client = http.client.HTTPConnection("127.0.0.1", PORT, timeout=1)
        try:
            client.request("GET", "/")
            if client.getresponse().status < 500:
                return
        except OSError:
            pass
        finally:
            client.close()
        time.sleep(0.25)
    raise RuntimeError("Application did not respond on port 8080")


def fps_observation(page, step, expect):
    locator = page.locator(step["selector"])
    expect(locator).to_be_visible()
    locator.scroll_into_view_if_needed()
    duration_ms = step.get("duration_ms", 1000)
    minimum_fps = step.get("minimum_fps", 10)
    metrics = page.evaluate(FPS_SAMPLE, duration_ms)
    observation = {"selector": step["selector"], "minimum_fps": minimum_fps,
                   "criteria": step.get("criteria", []), **metrics}
    if metrics["fps"] < minimum_fps:
        print("Browser step failed: " + json.dumps({"action": "fps", **observation}), flush=True)
        raise RuntimeError(f"Measured FPS {metrics['fps']} is below the required {minimum_fps}")
    return observation


def goto_observation(response, step):
    """Record the navigation response type and enforce an optional media-type assertion."""
    content_type = response.headers.get("content-type", "")[:160]
    observation = {"path": urlsplit(response.url).path, "http_status": response.status,
                   "content_type": content_type}
    expected_content_type = step.get("expect_content_type")
    if expected_content_type and content_type.split(";", 1)[0].strip().casefold() != expected_content_type.casefold():
        observation["expected_content_type"] = expected_content_type
        print("Browser step failed: " + json.dumps({"action": "goto", **observation}), flush=True)
        raise RuntimeError(f"Expected Content-Type {expected_content_type}, received {content_type or 'none'}")
    return observation


def api_response_observation(response):
    """Summarize bounded local JSON API responses without logging arbitrary payloads."""
    parsed = urlsplit(response.url)
    if parsed.netloc != f"127.0.0.1:{PORT}" or not parsed.path.startswith("/api/"):
        return None
    content_type = response.headers.get("content-type", "")[:160]
    observation = {"method": response.request.method, "path": parsed.path, "http_status": response.status,
                   "content_type": content_type}
    if content_type.split(";", 1)[0].strip().casefold() != "application/json" or not response.ok:
        return observation
    try:
        body = response.body()
        if len(body) > 65_536:
            observation["json_bytes"] = len(body)
            return observation
        value = json.loads(body)
    except (ValueError, RuntimeError):
        return observation
    if isinstance(value, list):
        observation.update(json_type="array", item_count=len(value))
        if value and isinstance(value[0], dict):
            observation["item_keys"] = sorted(value[0])
    elif isinstance(value, dict):
        observation.update(json_type="object", json_keys=sorted(value))
        if isinstance(value.get("metadata"), dict):
            observation["metadata_keys"] = sorted(value["metadata"])
        for key in ("id", "name", "score", "type", "steps", "result"):
            item = value.get(key)
            if isinstance(item, str):
                observation[key] = item[:80]
            elif isinstance(item, (int, float)) and not isinstance(item, bool):
                observation[key] = item
    else:
        observation["json_type"] = type(value).__name__
    return observation


def restrict_network(route, local_requests, external_requests):
    """Capture local requests and abort every request outside the sandbox origin."""
    request = route.request
    parsed = urlsplit(request.url)
    if parsed.scheme in {"http", "https"} and parsed.netloc == f"127.0.0.1:{PORT}":
        local_requests.append({"method": request.method, "path": parsed.path})
        route.continue_()
    else:
        external_requests.append(parsed.hostname or "non-http")
        route.abort()


def application_safety_audit():
    """Report shell and dynamic-code constructs in application source files."""
    scanned, shell_calls, eval_calls = [], [], []
    excluded = {".venv", "__pycache__", "node_modules", "tests"}
    for path in sorted(WORK.rglob("*")):
        if not path.is_file() or excluded.intersection(path.parts) or path.suffix not in {
                ".py", ".js", ".mjs", ".cjs", ".html"}:
            continue
        relative = path.relative_to(WORK).as_posix()
        scanned.append(relative)
        source = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".py":
            tree = ast.parse(source, filename=relative)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                function = node.func
                name = function.id if isinstance(function, ast.Name) else function.attr if isinstance(function, ast.Attribute) else ""
                module = function.value.id if isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name) else ""
                if name in {"eval", "exec", "execfile"}:
                    eval_calls.append({"file": relative, "line": node.lineno, "call": name})
                if ((module == "os" and name in {"system", "popen", "execv", "execve", "execvp", "execvpe"})
                        or (module == "subprocess" and name in {"Popen", "run", "call", "check_call", "check_output"})
                        or any(keyword.arg == "shell" and isinstance(keyword.value, ast.Constant)
                               and keyword.value.value is True for keyword in node.keywords)):
                    shell_calls.append({"file": relative, "line": node.lineno, "call": name or "shell=True"})
        else:
            for pattern, destination, label in (
                    (r"\b(?:eval|Function)\s*\(", eval_calls, "dynamic-code"),
                    (r"\b(?:child_process\.)?(?:exec|execFile|execSync|spawn|spawnSync)\s*\(",
                     shell_calls, "shell")):
                for match in re.finditer(pattern, source):
                    destination.append({"file": relative, "line": source.count("\n", 0, match.start()) + 1,
                                        "call": label})
    report = {"files_scanned": scanned, "shell_calls": shell_calls, "eval_calls": eval_calls,
              "passed": not shell_calls and not eval_calls}
    print("Application safety audit: " + json.dumps(report), flush=True)
    return report


@contextmanager
def web_app(config):
    with subprocess.Popen(command(config), **start_arguments()) as app:
        try:
            wait_app(app)
            with closing(http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)) as client:
                client.request("GET", "/")
                result = client.getresponse()
                if not 200 <= result.status < 400:
                    raise RuntimeError(f"Application root returned HTTP {result.status}")
            yield
        finally:
            app.terminate()
            try:
                app.wait(timeout=3)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait()


def build(config, *, check_web=True):
    runtime = config["runtime"]
    if runtime == "python":
        run([sys.executable, "-m", "compileall", "-q", "."])
    if runtime in ("node", "static"):
        for path in sorted(WORK.rglob("*")):
            if "node_modules" not in path.parts and path.suffix in (".js", ".mjs", ".cjs"):
                run(["node", "--check", str(path.relative_to(WORK))], timeout=10)
    if config["mode"] == "artifact":
        run(command(config), timeout=20)
    elif check_web:
        with web_app(config):
            pass


def browser_journeys(journeys):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(service_workers="block")
        local_requests, external_requests, api_responses = [], [], []
        context.route("**/*", lambda route: restrict_network(route, local_requests, external_requests))
        page = context.new_page()
        page.set_default_timeout(4500)
        def capture_api_response(response):
            api_responses.append(response)

        page.on("response", capture_api_response)
        page_errors = []
        console_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)[:240]))
        page.on("console", lambda message: console_errors.append(message.text[:240]) if message.type == "error" else None)
        print(f"Chromium version: {browser.version}", flush=True)
        try:
            for journey in journeys:
                print("Browser journey: " + journey["name"], flush=True)
                response_start = len(api_responses)
                for step in journey["steps"]:
                    action = step["action"]
                    observation = {"action": action}
                    if action == "goto":
                        response = page.goto(ORIGIN + step["path"], wait_until="domcontentloaded", timeout=9000)
                        if not response or not response.ok:
                            raise RuntimeError("Browser navigation failed")
                        observation.update(goto_observation(response, step))
                    elif action == "title":
                        expect(page).to_have_title(step["value"])
                        observation["title"] = page.title()[:240]
                    elif action == "fps":
                        observation.update(fps_observation(page, step, expect))
                    else:
                        locator = page.locator(step["selector"])
                        observation["selector"] = step["selector"]
                        if action == "visible":
                            expect(locator).to_be_visible()
                        elif action == "text":
                            expect(locator).to_contain_text(step["value"])
                            observation["text"] = (locator.text_content() or "")[:240]
                        elif action == "click":
                            locator.click()
                        elif action == "fill":
                            locator.fill(step["value"])
                    print("Browser step passed: " + json.dumps(observation), flush=True)
                for response in api_responses[response_start:]:
                    evidence = api_response_observation(response)
                    if evidence:
                        print("Browser API response: " + json.dumps(evidence), flush=True)
            request_paths = sorted({f"{item['method']} {item['path']}" for item in local_requests})
            network = {"local_requests": request_paths, "external_requests_blocked": len(external_requests),
                       "external_fetches": 0}
            print("Browser network audit: " + json.dumps(network), flush=True)
            diagnostics = {"uncaught_errors": len(page_errors), "console_errors": len(console_errors),
                           "messages": (page_errors + console_errors)[:5]}
            print("Browser diagnostics: " + json.dumps(diagnostics), flush=True)
            if external_requests:
                raise RuntimeError("Application attempted an external network request; the sandbox blocked it")
        finally:
            browser.close()


def qa(config):
    build(config, check_web=False)
    if config["mode"] == "web":
        application_safety_audit()
    if config["runtime"] == "python":
        run([app_python(), "-c", """
import sys
import unittest
from pathlib import Path

suite = unittest.TestLoader().discover('.')
if not suite.countTestCases() and Path('tests').is_dir():
    suite = unittest.TestLoader().discover('tests')
if not suite.countTestCases():
    sys.exit(2)
sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
"""])
    if config["runtime"] == "node":
        run(["node", "--test"])
    if config["mode"] == "web":
        suites = json.loads(Path("/checks/journeys.json").read_text())
        with web_app(config):
            browser_journeys(suites)
    print("All execution checks passed.", flush=True)


def relay():
    request = json.load(sys.stdin)
    connection = http.client.HTTPConnection("127.0.0.1", PORT, timeout=8)
    try:
        connection.request(request["method"], request["path"], base64.b64decode(request["body"]),
                           headers=request["headers"])
        response = connection.getresponse()
        body = response.read(LIMIT + 1)
        if len(body) > LIMIT:
            raise RuntimeError("Preview response exceeded size limit")
        headers = [[key, value] for key, value in response.getheaders() if key.lower() in {
            "content-type", "cache-control", "location", "etag", "last-modified", "content-encoding",
        }]
        print(json.dumps({"status": response.status, "headers": headers, "body": base64.b64encode(body).decode()}))
    finally:
        connection.close()


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "relay":
        relay()
    else:
        configuration = prepare()
        if action == "qa":
            qa(configuration)
        elif action == "build":
            build(configuration)
        elif action == "serve":
            arguments = start_arguments()
            os.chdir(WORK)
            executable, *argv = command(configuration)
            os.execvpe(executable, [executable, *argv], arguments["env"])
        else:
            raise ValueError("Unknown runtime action")
