import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import {
  buildHudProbeCommand,
  buildHudStopCommand,
  createHudController,
  createTitleFetcher,
  parseTranscript,
  resolveTargetConversation,
} from '../sidecars/context_meter/core.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');

test('P0 regression: ListConversations uses non-blocking singleflight + exponential backoff and never DDoSes language_server', async () => {
  let requestCount = 0;
  let abortedCount = 0;
  let lastPayload = null;
  let serverDelayMs = 180;
  let statusCode = 200;

  const server = http.createServer((req, res) => {
    requestCount += 1;
    res.on('close', () => {
      if (!res.writableEnded) abortedCount += 1;
    });
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      try {
        lastPayload = JSON.parse(Buffer.concat(chunks).toString('utf-8'));
      } catch {
        lastPayload = null;
      }
      setTimeout(() => {
        if (res.writableEnded || res.destroyed) return;
        res.writeHead(statusCode, { 'Content-Type': 'application/json' });
        res.end(
          JSON.stringify({
            conversations: [{ id: '11111111-1111-1111-1111-111111111111', annotations: { title: 'Live Title' } }],
          }),
        );
      }, serverDelayMs);
    });
  });

  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const { port } = server.address();

  try {
    let fakeNow = 100_000;
    const fetcher = createTitleFetcher({
      nowFn: () => fakeNow,
      env: { ANTIGRAVITY_LS_ADDRESS: `127.0.0.1:${port}`, ANTIGRAVITY_CSRF_TOKEN: 'test-csrf' },
      timeoutMs: 80, // 小于 serverDelayMs，复现服务端响应慢触发超时
      baseBackoffMs: 30_000,
      maxBackoffMs: 300_000,
      successTtlMs: 60_000,
    });

    // 1. 突发 25 次并发轮询，必须立刻非阻塞返回且只打出 1 个 in-flight 请求
    const t0 = Date.now();
    for (let i = 0; i < 25; i++) {
      const m = fetcher.getTitles();
      assert.equal(m.size, 0);
    }
    assert.ok(Date.now() - t0 < 50, 'getTitles() must never block callers');
    assert.equal(fetcher.getState().hasInFlight, true);
    await fetcher.getInFlight();
    assert.equal(requestCount, 1, 'singleflight must collapse concurrent polls into 1 upstream call');
    assert.deepEqual(lastPayload, { pageSize: 30, includeArchived: false });
    assert.equal(fetcher.getState().consecutiveFailures, 1);

    // 2. 冷却期（30s）内持续轮询 50 次，绝不再轰炸服务端
    fakeNow += 29_000;
    for (let i = 0; i < 50; i++) {
      fetcher.getTitles();
    }
    assert.equal(requestCount, 1, 'must stay silent during 30s backoff window');

    // 3. 30s 后再次尝试仍失败 -> 退避翻倍至 60s
    fakeNow += 2_000;
    fetcher.getTitles();
    await fetcher.getInFlight();
    assert.equal(requestCount, 2);
    assert.equal(fetcher.getState().consecutiveFailures, 2);

    fakeNow += 59_000;
    fetcher.getTitles();
    assert.equal(requestCount, 2, 'second failure must back off for 60s');

    // 4. 服务端恢复正常响应 -> 60s 后成功拉取标题，清零失败计数，并缓存 60s
    serverDelayMs = 10;
    fakeNow += 2_000;
    fetcher.getTitles();
    await fetcher.getInFlight();
    assert.equal(requestCount, 3);
    assert.equal(fetcher.getState().consecutiveFailures, 0);
    assert.equal(fetcher.getTitles().get('11111111-1111-1111-1111-111111111111'), 'Live Title');

    // 5. 成功缓存期（60s）内不再请求
    fakeNow += 55_000;
    fetcher.getTitles();
    assert.equal(requestCount, 3);
    assert.ok(abortedCount <= 2);
  } finally {
    server.close();
  }
});

test('P1 regression: Windows HUD PowerShell probe & stop scripts have zero syntax errors', { skip: process.platform !== 'win32' }, () => {
  for (const script of [buildHudProbeCommand(), buildHudStopCommand()]) {
    assert.ok(!script.includes('-and;'), 'must never inject semicolon after -and');
    const out = execFileSync(
      'powershell.exe',
      [
        '-NoProfile',
        '-Command',
        '$err = $null; $tok = $null; [void][System.Management.Automation.Language.Parser]::ParseInput($env:TEST_PS_SRC, [ref]$tok, [ref]$err); if ($err.Count -gt 0) { $err | ForEach-Object { $_.Message }; exit 1 }; "OK"',
      ],
      {
        encoding: 'utf-8',
        env: { ...process.env, TEST_PS_SRC: script },
      },
    ).trim();
    assert.equal(out, 'OK');
  }
});

test('P2 regression: HUD controller distinguishes probe failure from confirmed process exit', async () => {
  const dummyScript = join(REPO_ROOT, 'hud', 'context_hud.pyw');

  // 场景 A：Stop-Process 后探测持续超时/报错 -> 绝不谎报关闭成功
  const failingCtrl = createHudController({
    hudScriptPath: dummyScript,
    supported: true,
    execPsImpl: async () => ({ ok: false, stdout: '', error: 'ps-timeout' }),
    sleepFn: async () => {},
  });
  const stopFail = await failingCtrl.stopHud();
  assert.equal(stopFail.ok, false);
  assert.equal(stopFail.error, 'stop-probe-failed');

  // 场景 B：探测明确成功返回 '0' -> 才确认退出
  let probeCalls = 0;
  const okCtrl = createHudController({
    hudScriptPath: dummyScript,
    supported: true,
    execPsImpl: async (cmd) => {
      if (cmd.includes('Stop-Process')) return { ok: true, stdout: '' };
      probeCalls += 1;
      return { ok: true, stdout: probeCalls === 1 ? '1' : '0' };
    },
    sleepFn: async () => {},
  });
  const stopOk = await okCtrl.stopHud();
  assert.equal(stopOk.ok, true);
  assert.equal(stopOk.running, false);
});

test('P2 regression: resolveTargetConversation accepts explicit Hook transcriptPath without cid substring & marks pending empty session', () => {
  const tmp = mkdtempSync(join(tmpdir(), 'agy-cw-sidecar-'));
  try {
    const appData = join(tmp, 'appdata');
    const pluginData = join(tmp, 'pdata');
    const customDir = join(tmp, 'CustomStorage');
    mkdirSync(join(appData, 'brain', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', '.system_generated', 'logs'), { recursive: true });
    mkdirSync(pluginData, { recursive: true });
    mkdirSync(customDir, { recursive: true });

    const oldTp = join(appData, 'brain', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', '.system_generated', 'logs', 'transcript.jsonl');
    writeFileSync(oldTp, `${JSON.stringify({ type: 'PLANNER_RESPONSE', input_tokens: 500, output_tokens: 10 })}\n`, 'utf-8');

    // Hook 显式提供的日志路径名中不含 cid 且路径大小写不同
    const explicitTp = join(customDir, 'explicit_session.jsonl');
    writeFileSync(explicitTp, `${JSON.stringify({ type: 'PLANNER_RESPONSE', input_tokens: 1234, output_tokens: 56 })}\n`, 'utf-8');

    const activeCid = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';
    writeFileSync(
      join(pluginData, 'active_state.json'),
      JSON.stringify({
        activeConversationId: activeCid,
        activeTranscriptPath: explicitTp,
        updatedTs: Date.now() / 1000 + 60,
      }),
      'utf-8',
    );

    const env = { ANTIGRAVITY_APP_DATA_DIR: appData, PLUGIN_DATA: pluginData };
    const resolved = resolveTargetConversation('', { pluginRoot: tmp, env });
    assert.equal(resolved.conversationId, activeCid);
    assert.equal(resolved.transcriptPath, explicitTp);
    assert.equal(resolved.source, 'active_hook');

    // 切换到尚无日志的新会话 -> 返回 active_hook_pending，绝不回退成旧会话 A
    const pendingCid = 'cccccccc-cccc-cccc-cccc-cccccccccccc';
    writeFileSync(
      join(pluginData, 'active_state.json'),
      JSON.stringify({
        activeConversationId: pendingCid,
        activeTranscriptPath: '',
        updatedTs: Date.now() / 1000 + 120,
      }),
      'utf-8',
    );
    const pending = resolveTargetConversation('', { pluginRoot: tmp, env });
    assert.equal(pending.conversationId, pendingCid);
    assert.equal(pending.source, 'active_hook_pending');
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('parseTranscript handles >512KB files via head+tail chunks and skips malformed token rows', () => {
  const tmp = mkdtempSync(join(tmpdir(), 'agy-cw-large-'));
  try {
    const tp = join(tmp, 'transcript.jsonl');
    const head = `${JSON.stringify({ type: 'USER_INPUT', step_index: 1, content: '<USER_REQUEST>大日志标题测试</USER_REQUEST>' })}\n`;
    const padLine = `${JSON.stringify({ type: 'TOOL_RESULT', payload: 'x'.repeat(1024) })}\n`;
    const body = padLine.repeat(600); // >600 KB
    const tail = [
      JSON.stringify({ type: 'PLANNER_RESPONSE', step_index: 2, input_tokens: 'not-a-number', output_tokens: 10 }),
      JSON.stringify({ type: 'PLANNER_RESPONSE', step_index: 3, model: 'gemini-2.5-pro', input_tokens: 4000, cache_read_tokens: 16000, output_tokens: 500 }),
    ].join('\n') + '\n';
    writeFileSync(tp, head + body + tail, 'utf-8');

    const parsed = parseTranscript(tp, new Map());
    assert.equal(parsed.firstUserText, '大日志标题测试');
    assert.equal(parsed.lastEntry.usedTokens, 20500);
    assert.equal(parsed.lastEntry.stepIndex, 3);
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('P2 & P3 frontend regressions: slow poll coalescing, pending empty session full reset, and HUD toggle disabled lock', async () => {
  const html = readFileSync(join(REPO_ROOT, 'sidecars', 'context_meter', 'index.html'), 'utf-8');
  const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>\s*<\/body>/);
  assert.ok(scriptMatch, 'index.html inline script not found');

  // 最小 DOM 桩以在隔离 VM 中实跑真实前端脚本
  const elements = new Map();
  function makeEl(id = '') {
    const classes = new Set();
    const listeners = new Map();
    const el = {
      id,
      textContent: '',
      innerHTML: '',
      value: '',
      title: '',
      disabled: false,
      hidden: false,
      className: '',
      dataset: {},
      style: {},
      classList: {
        toggle: (c, force) => {
          const on = force === undefined ? !classes.has(c) : Boolean(force);
          if (on) classes.add(c);
          else classes.delete(c);
          el.className = [...classes].join(' ');
        },
        remove: (c) => {
          classes.delete(c);
          el.className = [...classes].join(' ');
        },
        contains: (c) => classes.has(c),
      },
      addEventListener: (ev, fn) => {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      dispatch: async (ev, payload = {}) => {
        for (const fn of listeners.get(ev) || []) {
          await fn({ target: el, stopPropagation() {}, ...payload });
        }
      },
      querySelectorAll: () => [],
    };
    if (id) elements.set(id, el);
    return el;
  }

  for (const id of [
    'btn-hud', 'btn-follow', 'btn-refresh', 'conv-select', 'limit-pills',
    'model-tag', 'used-big', 'limit-sub', 'pct-badge', 'bar-fill',
    'comfort-tick', 'remaining-txt', 'comfort-txt', 'checkpoint-note',
    'm-hit', 'm-cached', 'm-uncached', 'm-prompt', 'm-output', 'm-turns',
    'm-cum', 'm-cp', 'chart-box', 'chart-tip', 'conv-count', 'conv-list',
  ]) {
    makeEl(id);
  }

  const intervals = [];
  let ctxGate = null;
  let hudPostGate = null;
  let ctxResponseMode = 'heavy';
  let ctxFetchCount = 0;

  const fakeFetch = async (url, opts) => {
    if (url.startsWith('/api/context')) {
      ctxFetchCount += 1;
      if (ctxGate) await ctxGate.promise;
      const body =
        ctxResponseMode === 'heavy'
          ? {
              exists: true,
              conversationId: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
              model: 'claude-sonnet-4',
              usedTokens: 160000,
              limitTokens: 200000,
              usageRatio: 0.8,
              promptTokens: 158000,
              uncachedInputTokens: 8000,
              cacheReadTokens: 150000,
              outputTokens: 2000,
              cacheHitRate: 0.949,
              isPostCheckpoint: true,
              turnCount: 10,
              stepCount: 25,
              checkpointCount: 2,
              cumulative: { uncachedInputTokens: 50000, cacheReadTokens: 900000, outputTokens: 15000 },
              history: [{ stepIndex: 1, type: 'PLANNER_RESPONSE', usedTokens: 160000, cacheReadTokens: 150000, uncachedInputTokens: 8000, outputTokens: 2000, cacheHitRate: 0.949 }],
              updatedAt: '2026-12-11T15:00:00Z',
              comfortTokens: 100000,
              warnRatio: 0.75,
            }
          : {
              exists: false,
              pending: true,
              conversationId: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
              config: { model_limits: { default: 1000000 } },
            };
      return { ok: true, json: async () => body };
    }
    if (url.startsWith('/api/conversations')) {
      return { ok: true, json: async () => ({ conversations: [], activeConversationId: '' }) };
    }
    if (url === '/api/hud' && opts?.method === 'POST') {
      if (hudPostGate) await hudPostGate.promise;
      return { ok: true, json: async () => ({ supported: true, ok: true, running: true }) };
    }
    if (url === '/api/hud') {
      return { ok: true, json: async () => ({ supported: true, ok: true, running: false }) };
    }
    return { ok: false, json: async () => null };
  };

  function deferred() {
    let resolve;
    const promise = new Promise((r) => { resolve = r; });
    return { promise, resolve };
  }

  ctxGate = deferred();
  const sandbox = {
    location: { search: '' },
    URLSearchParams,
    document: { getElementById: (id) => elements.get(id) || makeEl(id) },
    window: {},
    fetch: fakeFetch,
    setInterval: (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; },
    console: { error() {}, log() {} },
    Date,
    Number,
    Math,
    String,
    Boolean,
    Promise,
    JSON,
  };
  vm.runInNewContext(scriptMatch[1], sandbox);

  // 1. 慢请求期间连续触发 3 次 1.5s 定时轮询 -> 应合并，不递增 loadSeq 杀死慢响应
  const pollTimer = intervals.find((x) => x.ms === 1500);
  const hudTimer = intervals.find((x) => x.ms === 5000);
  assert.ok(pollTimer && hudTimer);

  pollTimer.fn();
  pollTimer.fn();
  pollTimer.fn();
  assert.equal(ctxFetchCount, 1, 'slow poll must be coalesced rather than spawning duplicate requests');

  ctxGate.resolve();
  ctxGate = null;
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(elements.get('model-tag').textContent, 'claude-sonnet-4');
  assert.equal(elements.get('used-big').textContent, '160K');
  assert.equal(elements.get('m-hit').textContent, '94.9%');
  assert.ok(elements.get('comfort-txt').textContent.includes('100K'));

  // 2. 跟随尚无日志的新会话 -> 清空全部旧指标（模型、缓存率、压缩提醒、累计账单）并更新 selectedConvId
  ctxResponseMode = 'pending';
  pollTimer.fn();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(elements.get('model-tag').textContent, '-');
  assert.equal(elements.get('m-hit').textContent, '-');
  assert.equal(elements.get('comfort-txt').textContent, '');
  assert.equal(elements.get('checkpoint-note').hidden, true);
  assert.equal(elements.get('m-cum').textContent, '-');
  assert.equal(elements.get('m-cp').textContent, '压缩 0 次');

  // 3. HUD POST 进行中，5 秒 syncHudStatus 返回不得提前启用按钮
  hudPostGate = deferred();
  const clickPromise = elements.get('btn-hud').dispatch('click');
  assert.equal(elements.get('btn-hud').disabled, true);

  await hudTimer.fn();
  assert.equal(elements.get('btn-hud').disabled, true, 'syncHudStatus must not re-enable btn-hud during in-flight POST');

  hudPostGate.resolve();
  await clickPromise;
  assert.equal(elements.get('btn-hud').disabled, false);
  assert.equal(elements.get('btn-hud').textContent, '📌 悬浮条: 开');
});
