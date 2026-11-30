'use strict';

const { execFile } = require('node:child_process');
const { readFileSync } = require('node:fs');
const { createServer } = require('node:http');
const { join } = require('node:path');

function approvedConfig(config) {
  if (config?.authorizedTarget !== true || config.sandboxBoundary !== 'loopback-only' ||
      config.testAccountPermissions !== 'not-required' || config.executionApproved !== true) {
    throw new Error('Confirm the target, loopback sandbox, anonymous test permissions and explicit execution approval before running.');
  }
  let url;
  try {
    url = new URL(config.targetUrl);
  } catch {
    throw new Error('Supply a valid loopback target URL.');
  }
  if (!['http:', 'https:'].includes(url.protocol) || url.hostname !== '127.0.0.1' ||
      url.username || url.password || url.search || url.hash) {
    throw new Error('Use a 127.0.0.1 URL without credentials, query parameters or fragments.');
  }
  if (typeof config.expectedHeading !== 'string' || !config.expectedHeading.trim() ||
      !Number.isFinite(config.maxLatencyMs) || config.maxLatencyMs <= 0) {
    throw new Error('Supply the expected heading and a positive latency limit in milliseconds.');
  }
  return { url, expectedHeading: config.expectedHeading, maxLatencyMs: config.maxLatencyMs };
}

function check(name, passed, evidence = {}) {
  return { check: name, result: passed ? 'pass' : 'fail', ...evidence };
}

function observeBrowser({ url, expectedHeading }, fixture) {
  // Send inputs on stdin and suppress subprocess messages that can contain page content.
  return new Promise((resolve, reject) => {
    const child = execFile('python', [join(__dirname, 'browser.py')], {
      encoding: 'utf8', timeout: 14_000, maxBuffer: 4096,
      env: { PATH: process.env.PATH, HOME: process.env.HOME, LANG: 'C.UTF-8',
        PLAYWRIGHT_BROWSERS_PATH: process.env.PLAYWRIGHT_BROWSERS_PATH },
    }, (error, stdout) => error ? reject(error) : resolve(stdout));
    child.stdin.on('error', reject);
    child.stdin.end(JSON.stringify({ target: url.href, expectedHeading, fixture }));
  });
}

async function browserChecks(approved, fixture) {
  let observed;
  try {
    observed = JSON.parse(await observeBrowser(approved, fixture));
  } catch {
    return [check('Browser execution', false, { reason: 'Playwright unavailable, failed or exceeded its time limit.' })];
  }
  return [
    check('Browser document status', observed.status === 200, { httpStatus: observed.status }),
    check('Expected heading is visible', observed.headingVisible),
    check('WebGL completes a framebuffer read', observed.webgl?.pixelMatches === true,
      { webgl: observed.webgl, environment: fixture ? 'software rendering in fixture' : 'browser rendering' }),
  ];
}

async function assess(config, { fixture = false, browser = false } = {}) {
  const approved = approvedConfig(config);
  const checks = [];
  const samples = [];
  for (let index = 0; index < 5; index++) {
    const start = performance.now();
    try {
      const response = await fetch(approved.url, { redirect: 'manual', signal: AbortSignal.timeout(2000) });
      const latencyMs = Math.round((performance.now() - start) * 100) / 100;
      samples.push({ httpStatus: response.status, latencyMs });
      if (index === 0) {
        checks.push(check('HTML content type', /^text\/html(?:;|$)/i.test(response.headers.get('content-type') || '')));
        checks.push(check('Content type sniffing protection', response.headers.get('x-content-type-options')?.toLowerCase() === 'nosniff'));
      }
      await response.body?.cancel();
    } catch {
      samples.push({ httpStatus: null, latencyMs: null, reason: 'HTTP request failed or timed out' });
      if (index === 0) {
        for (const name of ['HTML content type', 'Content type sniffing protection']) {
          checks.push({ check: name, result: 'not_run', reason: 'No response headers received.' });
        }
      }
    }
  }
  checks.push(check('HTTP responses are successful', samples.every(({ httpStatus }) => httpStatus === 200), { samples }));
  const measured = samples.map(({ latencyMs }) => latencyMs).filter(Number.isFinite);
  const maxMs = measured.length ? Math.max(...measured) : null;
  checks.push(check('Response header latency meets limit',
    measured.length === samples.length && maxMs <= approved.maxLatencyMs, { maxMs, limitMs: approved.maxLatencyMs }));
  if (browser) {
    checks.push(...await browserChecks(approved, fixture));
  } else {
    for (const name of ['Browser document status', 'Expected heading is visible', 'WebGL completes a framebuffer read']) {
      checks.push({ check: name, result: 'not_run', reason: 'Browser pass requires the Playwright QA image.' });
    }
  }
  return { report: 'Assessment Report', observedAt: new Date().toISOString(),
    scope: fixture ? 'bundled sandbox fixture' : 'operator-approved loopback target', checks };
}

async function withFixture(operation) {
  const server = createServer((request, response) => {
    response.writeHead(request.url === '/' ? 200 : 404,
      { 'Content-Type': 'text/html; charset=utf-8', 'X-Content-Type-Options': 'nosniff' });
    response.end('<!doctype html><html lang="en"><title>Assessment fixture</title><h1>Assessment fixture</h1></html>');
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  try {
    return await operation({
      targetUrl: 'http://127.0.0.1:' + server.address().port + '/',
      authorizedTarget: true, sandboxBoundary: 'loopback-only',
      testAccountPermissions: 'not-required', executionApproved: true,
      expectedHeading: 'Assessment fixture', maxLatencyMs: 1500,
    });
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

async function main(args) {
  const browser = args[0] === '--browser';
  const configPath = args[browser ? 1 : 0];
  if (args.length > (browser ? 2 : 0)) {
    throw new Error('Use no arguments or --browser with an optional approval JSON file.');
  }
  let report;
  if (configPath) {
    let config;
    try {
      config = JSON.parse(readFileSync(configPath, 'utf8'));
    } catch {
      throw new Error('Could not read the approval JSON file.');
    }
    report = await assess(config, { browser });
  } else {
    report = await withFixture((config) => assess(config, { fixture: true, browser }));
  }
  console.log(JSON.stringify(report, null, 2));
  if (report.checks.some(({ result }) => result === 'fail')) process.exitCode = 1;
}

if (require.main === module) {
  main(process.argv.slice(2)).catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
}

module.exports = { assess, withFixture };
