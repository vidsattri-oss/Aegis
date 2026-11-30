# Sandbox Assessment Report

This Node artifact makes five sequential HTTP GET requests and records their status and response-header latency. It checks the HTML content type and inspects the `X-Content-Type-Options` header. The browser pass checks the initial document status and expected visible heading, then measures a WebGL framebuffer read.

Run the complete bundled fixture with the local QA image. It hosts the fixture and Chromium in the same Docker container with no external network access.

```sh
docker run --rm --network none --shm-size=256m \
  --mount "type=bind,source=$PWD/examples/sandbox-assessment,target=/assessment,readonly" \
  aegis-qa:local node /assessment/assessment.cjs --browser > assessment-report.json
```

The WebGL measurement characterizes the browser environment. The fixture uses Chromium software rendering. [Chromium SwiftShader documentation](https://chromium.googlesource.com/chromium/src/+/main/docs/gpu/swiftshader.md)

The standard artifact entry point runs the HTTP portion against the bundled fixture. It marks the browser checks as `not_run`. The `--browser` flag requires Python Playwright and Chromium, which the local QA image supplies. A failed check writes the report and returns a nonzero exit status.

## Assess an approved loopback service

Use a separate local sandbox that has both the assessment dependencies and an anonymous read-only page. Supply its approval JSON as the argument after `--browser`. The target must be reachable at `127.0.0.1` within that sandbox. Fill in the target, expected visible heading, and latency limit. Set each approval field only after verifying the corresponding prerequisite.

```json
{
  "targetUrl": "http://127.0.0.1:8080/",
  "authorizedTarget": true,
  "sandboxBoundary": "loopback-only",
  "testAccountPermissions": "not-required",
  "executionApproved": true,
  "expectedHeading": "Expected heading",
  "maxLatencyMs": 1500
}
```

Reports contain only measured outcomes and fixed check descriptions. The runner accepts anonymous pages and omits URLs, response bodies, header values, cookies, and browser console output. The browser context blocks other origins, write requests, redirects, service workers, and WebSockets. [Playwright browser context documentation](https://playwright.dev/python/docs/api/class-browsercontext)
