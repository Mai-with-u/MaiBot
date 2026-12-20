'use strict';

const assert = require('node:assert/strict');
const { webcrypto } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { test } = require('node:test');
const { setImmediate: flush } = require('node:timers/promises');
const vm = require('node:vm');

const androidWeb = resolve(__dirname, '../../pet-clients/android/app/src/main/web');
const desktopRenderer = resolve(__dirname, '../../pet-clients/desktop/renderer');
const channelSource = readFileSync(resolve(androidWeb, 'channel.js'), 'utf8');
const adapterSource = readFileSync(resolve(androidWeb, 'adapter.js'), 'utf8');
const bridgeSource = readFileSync(resolve(desktopRenderer, 'bridge.js'), 'utf8');
const transportSource = readFileSync(resolve(desktopRenderer, 'transport.js'), 'utf8');

function attachPort(windowTarget, handler) {
  const pagePort = {
    onmessage: null,
    postMessage(raw) {
      const call = JSON.parse(raw);
      Promise.resolve().then(() => handler(call)).then(
        result => pagePort.onmessage?.({ data: JSON.stringify({ id: call.id, result: result ?? null, error: null }) }),
        error => pagePort.onmessage?.({ data: JSON.stringify({ id: call.id, error: error.message || String(error) }) }),
      );
    },
  };
  const event = new Event('message');
  event.data = 'maibot-native-channel';
  event.ports = [pagePort];
  windowTarget.dispatchEvent(event);
}

function setupTransport({ readyResult, fetchImpl }) {
  const server = 'https://pet.test';
  const messages = [], fetchPaths = [], timers = new Map();
  const location = new URL(server + '/auth');
  const windowTarget = new EventTarget();
  Object.assign(windowTarget, {
    top: windowTarget,
    self: windowTarget,
    location,
    __petTransportConfig: { server, nonce: 'android-nonce' },
  });
  const context = {
    window: windowTarget,
    document: new EventTarget(),
    location,
    URL,
    Event,
    TextEncoder,
    TextDecoder,
    AbortController,
    AbortSignal: {},
    Blob,
    FileReader: class {},
    WebSocket: class extends EventTarget {},
    console,
    setTimeout(callback, ms) {
      const id = Symbol();
      timers.set(id, { callback, ms });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    setInterval() {},
    clearInterval() {},
    fetch(url, options) {
      const pathname = new URL(url).pathname;
      fetchPaths.push(pathname);
      return fetchImpl(pathname, options);
    },
  };
  vm.runInNewContext(channelSource, context);
  attachPort(windowTarget, ({ command, payload }) => {
    assert.equal(command, 'transport_message');
    assert.equal(payload.nonce, 'android-nonce');
    messages.push(payload.payload);
    if (payload.payload.type === 'ready') return readyResult;
    return null;
  });
  vm.runInNewContext(transportSource, context);

  function fireTimer(ms) {
    const entry = [...timers].find(([, timer]) => timer.ms === ms);
    if (!entry) return false;
    const [id, { callback }] = entry;
    timers.delete(id);
    callback();
    return true;
  }

  return { messages, fetchPaths, timers, fireTimer };
}

function setupPetBridge(onNativeRequest) {
  const windowTarget = new EventTarget();
  const documentTarget = new EventTarget();
  const context = {
    window: windowTarget,
    document: documentTarget,
    Event,
    crypto: webcrypto,
    console,
    setTimeout,
    clearTimeout,
  };
  vm.runInNewContext(channelSource, context);
  vm.runInNewContext(adapterSource, context);
  vm.runInNewContext(bridgeSource, context);
  attachPort(windowTarget, ({ command, payload }) => {
    assert.equal(command, 'request');
    return onNativeRequest(payload);
  });
  return windowTarget.desktopPetBridge.api;
}

test('Android ready returning null triggers disconnect stop without any HTTP requests (#2621)', async () => {
  const ctx = setupTransport({
    readyResult: null,
    fetchImpl: () => { throw new Error('unexpected fetch'); },
  });
  await flush();
  await flush();
  assert.deepEqual(ctx.messages, [
    { type: 'ready' },
    { type: 'state', connected: false, text: '已断开连接' },
  ]);
  assert.deepEqual(ctx.fetchPaths, []);
  assert.equal(ctx.timers.size, 0);
});

test('Android ready returning {tryToken: false, forceToken: false} starts auth polling cleanly (#2621)', async () => {
  const botId = 'a'.repeat(32);
  const ctx = setupTransport({
    readyResult: { tryToken: false, forceToken: false },
    fetchImpl: pathname => {
      if (pathname === '/api/webui/auth/check') return Response.json({ authenticated: true });
      if (pathname === '/api/host/bots') return Response.json({ bots: [{ bot_id: botId, name: '麦麦', status: 'online' }] });
      throw new Error(`unexpected path: ${pathname}`);
    },
  });
  await flush();
  assert.equal(ctx.fireTimer(0), true);
  await flush();
  assert.deepEqual(ctx.fetchPaths, ['/api/webui/auth/check', '/api/host/bots']);
  assert.ok(!ctx.messages.some(({ type }) => type === 'token_required'));
  assert.deepEqual(ctx.messages.find(({ type }) => type === 'authenticated'), {
    type: 'authenticated',
    bots: [{ bot_id: botId, name: '麦麦', status: 'online' }],
  });
});

test('Android adapter skin_asset validates input, caches prefetched assets, and deduplicates in-flight requests', async () => {
  const digest = 'a'.repeat(64);
  const dataUrl = 'data:image/png;base64,iVBORw0KGgo=';
  let calls = 0;
  let releasePending;
  const api = setupPetBridge(async ({ method, path, payload }) => {
    calls++;
    assert.equal(method, 'GET');
    assert.equal(path, `/skins/assets/${digest}`);
    assert.equal(payload, null);
    await new Promise(resolve => { releasePending = resolve; });
    return { data_url: dataUrl };
  });

  await assert.rejects(() => api.skin_asset('not-a-sha256'), /无效皮肤资源 ID/);
  await assert.rejects(() => api.skin_asset(digest, false, true), /本机没有该皮肤图片/);
  assert.equal(calls, 0);

  const first = api.skin_asset(digest, true, false);
  const second = api.skin_asset(digest, false, false);
  await flush();
  assert.equal(calls, 1);
  releasePending();

  assert.equal(await first, null);
  assert.equal(await second, dataUrl);
  assert.equal(await api.skin_asset(digest, false, true), dataUrl);
  assert.equal(await api.skin_asset(digest, true, false), null);
  assert.equal(calls, 1);
});

test('Android adapter skin_asset rejects invalid responses without caching and evicts oldest LRU entry', async () => {
  let rejectNext = true;
  const calls = [];
  const api = setupPetBridge(async ({ path }) => {
    calls.push(path);
    if (rejectNext) return { data_url: 'https://evil.example/a.png' };
    return { data_url: 'data:image/webp;base64,aW1hZ2U=' };
  });

  const digest0 = '0'.repeat(64);
  await assert.rejects(() => api.skin_asset(digest0), /无效皮肤资源响应/);
  await assert.rejects(() => api.skin_asset(digest0, false, true), /本机没有该皮肤图片/);

  rejectNext = false;
  for (let i = 0; i < 65; i++) {
    const digest = i.toString(16).padStart(64, '0');
    assert.equal(await api.skin_asset(digest), 'data:image/webp;base64,aW1hZ2U=');
  }
  assert.equal(calls.length, 66);

  // Digest 0 was evicted when the 65th entry arrived; digest 64 remains cached.
  await assert.rejects(() => api.skin_asset(digest0, false, true), /本机没有该皮肤图片/);
  const digest64 = (64).toString(16).padStart(64, '0');
  assert.equal(await api.skin_asset(digest64, false, true), 'data:image/webp;base64,aW1hZ2U=');
  assert.equal(calls.length, 66);
});
