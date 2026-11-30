'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const { assess, withFixture } = require('./assessment.cjs');

test('prerequisites reject unapproved or out-of-scope runs before making requests', async () => {
  await withFixture(async (config) => {
    for (const field of ['authorizedTarget', 'sandboxBoundary', 'testAccountPermissions', 'executionApproved']) {
      await assert.rejects(assess({ ...config, [field]: undefined }), /Confirm the target/);
    }
    for (const targetUrl of ['https://example.invalid/', config.targetUrl + '?example=value',
      config.targetUrl.replace('http://', 'http://user:example-value@')]) {
      await assert.rejects(assess({ ...config, targetUrl }), /Use a 127\.0\.0\.1 URL/);
    }
  });
});

test('reports measured HTTP results and marks unavailable browser checks', async () => {
  await withFixture(async (config) => {
    const report = await assess(config, { fixture: true });
    assert.equal(report.scope, 'bundled sandbox fixture');
    const http = report.checks.find(({ check }) => check === 'HTTP responses are successful');
    assert.equal(http.result, 'pass');
    assert.equal(http.samples.length, 5);
    assert.ok(http.samples.every(({ httpStatus, latencyMs }) => httpStatus === 200 && latencyMs >= 0));
    assert.equal(report.checks.find(({ check }) => check === 'Expected heading is visible').result, 'not_run');
    assert.ok(!JSON.stringify(report).includes(config.targetUrl));
    assert.ok(!JSON.stringify(report).includes(config.expectedHeading));
  });
});

test('failed live fixture requests surface real status and do not pass', async () => {
  await withFixture(async (config) => {
    const report = await assess({ ...config, targetUrl: config.targetUrl + 'missing' });
    const http = report.checks.find(({ check }) => check === 'HTTP responses are successful');
    assert.equal(http.result, 'fail');
    assert.ok(http.samples.every(({ httpStatus }) => httpStatus === 404));
  });
});
