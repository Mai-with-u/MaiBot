'use strict';
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { after, before, test } = require('node:test');
const { chromium } = require('playwright-core');

const root = path.resolve(__dirname, '..');
const url = file => pathToFileURL(path.join(root, 'web-dist', file)).href;
let browser;
before(async () => {
  execFileSync(process.execPath, [path.join(__dirname, 'prepare.cjs')]);
  browser = await chromium.launch(process.env.CHROME_PATH
    ? { executablePath: process.env.CHROME_PATH } : { channel: 'chrome' });
});
after(() => browser?.close());

async function pageFor(t, native = true, platform = 'Win32') {
  const page = await browser.newPage({ viewport: { width: 460, height: 440 } });
  page.setDefaultTimeout(3500);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  if (native) await page.addInitScript({ content: `
    Object.defineProperty(navigator, 'platform', {value: ${JSON.stringify(platform)}});
    window.calls = [];
    const defaults = { gameMode: [{code: 34, label: 'G'}], visibility: [], settings: [] };
    window.snapshot = {gameMode: false, bindings: structuredClone(defaults)};
    window.__TAURI_INTERNALS__ = { async invoke(command, payload) {
      window.calls.push({command, ...payload});
      const {method, args} = payload;
      if (command === 'pet_call') return method === 'todos' ? [] : null;
      if (command !== 'preferences_call') throw Error(command);
      if (method === 'panel_input' || method === 'panel_open') return null;
      if (method === 'get' || method === 'pet_mode')
        return new Promise(resolve => window.resolveRead = resolve);
      if (window.rejectNext) { const message = window.rejectNext; window.rejectNext = ''; throw Error(message); }
      if (method === 'game_mode') snapshot.gameMode = args[0];
      else if (method === 'bind') snapshot.bindings[args[0]] = args[1].map(code => ({code, label: 'K'}));
      else if (method === 'reset') snapshot.bindings = structuredClone(defaults);
      else if (!['begin_record', 'cancel_record'].includes(method)) throw Error(method);
      return snapshot;
    }};
    ${fs.readFileSync(path.join(root, 'renderer/bridge.js'), 'utf8')}
    ${fs.readFileSync(path.join(root, 'renderer/panels.js'), 'utf8')}
  ` });
  return page;
}

const notify = (page, type, detail) => page.evaluate(([name, data]) =>
  dispatchEvent(new CustomEvent(name, {detail: data})), [type, detail]);

test('orange sprout: a delayed native region covers the next fish-hug frames and leaves margins clear', async t => {
  const dir = path.resolve(root, '../../src/desktop_pet/presets/orange_sprout');
  const skin = JSON.parse(fs.readFileSync(path.join(dir, 'skin.json'), 'utf8'));
  const animation = skin.animations['fish-hug'];
  animation.duration_ms = animation.sequence.reduce((ms, frame) => ms + frame.duration_ms, 0);
  skin.animations.pose = {sequence: [{...animation.sequence[14], duration_ms: 1000}], duration_ms: 1000};
  skin.events.click = 'pose';
  skin.states.idle = 'fish-hug';
  skin.resources = {'fish-hug-1.webp': 'data:image/webp;base64,' + fs.readFileSync(path.join(dir, 'fish-hug-1.webp')).toString('base64')};
  const page = await pageFor(t, false);
  await page.addInitScript(() => {
    let now = 0;
    performance.now = () => now;
    window.requestAnimationFrame = fn => { window.tick = time => { now = time; fn(time); }; };
  });
  await page.goto(url('pet/index.html'));
  const result = await page.evaluate(async skin => {
    await window.petSkin.install(skin);
    const canvas = document.getElementById('skin-canvas');
    const {width, height} = canvas;
    const ctx = canvas.getContext('2d');
    const regionMask = () => {
      const mask = new Uint8Array(width * height);
      for (const [x, y, w, h] of window.petSkin.hitRegion()) {
        for (let row = y; row < y + h; row++) {
          const start = row * width + x;
          if (mask.subarray(start, start + w).includes(1)) throw Error('overlapping native rectangles');
          mask.fill(1, start, start + w);
        }
      }
      return mask;
    };
    const regions = [];
    let clipped = 0, marginHits = 0;
    for (let frame = 0; frame < skin.animations['fish-hug'].sequence.length + 3; frame++) {
      window.tick(frame * 50);
      const mask = regionMask();
      regions.push(mask);
      if (regions.length > 4) regions.shift();
      const pixels = ctx.getImageData(0, 0, width, height).data;
      for (let i = 0; i < mask.length; i++) {
        if (pixels[i * 4 + 3] >= 128 && regions.some(region => !region[i])) clipped++;
        if (mask[i] && (i % width < 4 || i % width >= width - 4)) marginHits++;
      }
    }
    window.tick(2500);
    const old = ctx.getImageData(0, 0, width, height).data;
    window.petSkin.event('click');
    window.tick(2500);
    const fading = regionMask();
    window.tick(2680);
    const settled = regionMask();
    const oldOnly = fading.some((hit, i) => hit && !settled[i] && old[i * 4 + 3] >= 128);
    return {clipped, marginHits, oldOnly};
  }, skin);
  assert.deepEqual(result, {clipped: 0, marginHits: 0, oldOnly: true});
});

test('packaged settings: unavailable shortcuts preserve bindings and game mode', async t => {
  const page = await pageFor(t);
  await page.goto(url('settings/settings.html'));
  await page.waitForFunction(() => !!window.resolveRead);
  await page.evaluate(() => {
    snapshot.shortcutError = '键盘注册失败';
    resolveRead(snapshot);
  });
  assert.match(await page.locator('#shortcut-status').innerText(), /键盘注册失败/);
  assert.equal(await page.locator('#reset').isDisabled(), true);
  assert.equal(await page.locator('#bindings button:enabled').count(), 0);
  assert.equal(await page.locator('[data-action="gameMode"] kbd').innerText(), 'G');
  await page.locator('#mode').click();
  assert.equal(await page.locator('#mode').isChecked(), true);
  assert.equal(await page.locator('#reset').isDisabled(), true);
});

test('packaged settings: snapshots, recording, errors, cancel, clear and reset', async t => {
  const page = await pageFor(t);
  await page.goto(url('settings/settings.html'));
  await page.waitForFunction(() => !!window.resolveRead);
  await page.evaluate(() => {
    const old = structuredClone(snapshot);
    snapshot.gameMode = true;
    dispatchEvent(new CustomEvent('desktop-preferences', {detail: snapshot}));
    resolveRead(old);
  });
  const mode = page.getByRole('switch', {name: '游戏模式'});
  assert.equal(await mode.isChecked(), true);
  await mode.click();
  assert.deepEqual(await page.evaluate(() => calls.at(-1).args), [false]);
  const row = page.locator('[data-action="gameMode"]');
  const control = name => row.getByRole('button', {name, exact: false});
  const keys = [{code: 37, label: 'K'}];
  await control('编辑').click();
  await notify(page, 'desktop-keys', {keys: [], error: '最多三个键'});
  assert.match(await row.innerText(), /最多三个键/);
  assert.equal(await control('确认').isDisabled(), true);
  await notify(page, 'desktop-keys', {keys});
  await page.evaluate(() => window.rejectNext = '绑定冲突');
  await control('确认').click();
  assert.match(await row.innerText(), /绑定冲突/);
  await control('取消').click();
  assert.match(await row.innerText(), /G/);
  await control('编辑').click();
  await notify(page, 'desktop-keys', {keys});
  await control('确认').click();
  assert.deepEqual(await page.evaluate(() => calls.at(-1).args), ['gameMode', [37]]);
  await control('清除').click();
  assert.deepEqual(await page.evaluate(() => calls.at(-1).args), ['gameMode', []]);
  await page.getByRole('button', {name: '恢复默认键位'}).click();
  assert.match(await row.innerText(), /G/);
  assert.deepEqual(await page.evaluate(() => calls.map(call => call.method)),
    ['get', 'game_mode', 'begin_record', 'bind', 'cancel_record', 'begin_record', 'bind', 'bind', 'reset']);
});

test('packaged settings: keyboard review, confirmation and cancellation after a recording error', async t => {
  const page = await pageFor(t);
  await page.goto(url('settings/settings.html'));
  await page.waitForFunction(() => !!window.resolveRead);
  await page.evaluate(() => resolveRead(snapshot));
  const row = page.locator('[data-action="gameMode"]');
  const focused = () => page.evaluate(() => document.activeElement.dataset.op);
  await row.locator('[data-op=edit]').press('Enter');
  await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(() => calls.at(-1).method), 'begin_record');
  await notify(page, 'desktop-keys', {keys: [{code:37, label:'K'}]});
  assert.equal(await focused(), 'confirm');
  await page.keyboard.press('Tab');
  assert.equal(await focused(), 'cancel');
  await page.keyboard.press('Shift+Tab');
  await page.keyboard.press('Enter');
  assert.deepEqual(await page.evaluate(() => calls.at(-1).args), ['gameMode', [37]]);
  assert.equal(await focused(), 'edit');
  await page.keyboard.press('Enter');
  await notify(page, 'desktop-keys', {keys: [], error: '读取失败'});
  assert.equal(await focused(), 'cancel');
  await page.keyboard.press('Enter');
  assert.equal(await page.evaluate(() => calls.at(-1).method), 'cancel_record');
});

async function panelPage(t, gameMode = false) {
  const page = await pageFor(t);
  await page.setViewportSize({width: 260, height: 600});
  await page.emulateMedia({reducedMotion: 'reduce'});
  await page.goto(url('pet/index.html'));
  await page.waitForFunction(() => !!window.resolveRead);
  await page.evaluate(mode => window.resolveRead(mode), gameMode);
  await page.waitForFunction(() => calls.some(call => call.method === 'ready'));
  return page;
}

test('panel layout: skin changes report canvas extents relative to the grip, not the bubble', async t => {
  const page = await panelPage(t);
  const bounds = await page.evaluate(async () => {
    for (const [width, height, anchor] of [[220, 240, [110, 240]], [220, 160, [95, 156]], [150, 107, [75, 107]]]) {
      await window.petSkin.install({id:'builtin', animations:{}, canvas:{
        width, height, anchor, bubble_anchor:[75, 22], hitbox:[0, 0, width, height],
      }});
    }
    return calls.filter(c => c.method === 'skin_bounds').map(c => c.args);
  });
  assert.deepEqual(bounds, [[110, 110, 264], [95, 125, 180], [75, 75, 131]]);
});

test('panel shortcuts: a failed input request keeps game mode inert and reports the error', async t => {
  const page = await panelPage(t, true);
  await page.evaluate(() => {
    const {invoke} = window.__TAURI_INTERNALS__;
    window.__TAURI_INTERNALS__.invoke = async (command, payload) => {
      if (payload.method === 'panel_input') throw Error('focus failed');
      return invoke(command, payload);
    };
  });
  const reported = page.waitForEvent('console', msg => msg.type() === 'error' && msg.text().includes('focus failed'));
  await notify(page, 'desktop-panel', 'chat');
  assert.match((await reported).text(), /开启面板输入/);
  assert.equal(await page.locator('#stage').evaluate(el => el.inert), true);
  assert.equal(await page.locator('#stage').getAttribute('data-mode'), 'idle');
});

test('panel shortcuts: disabling game mode ends temporary input without restoring pass-through', async t => {
  const page = await panelPage(t, true);
  await notify(page, 'desktop-panel', 'chat');
  await page.locator('#chat-input').waitFor();
  await notify(page, 'desktop-game-mode', false);
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => document.querySelector('#stage').dataset.mode === 'idle');
  assert.deepEqual(await page.evaluate(() => calls.filter(c => c.method === 'panel_input').map(c => c.args)), [[true]]);
  assert.equal(await page.locator('#stage').evaluate(el => el.inert), false);
});

test('panel shortcuts: focus, drafts, completed todos, exploration and temporary game input', async t => {
  const page = await panelPage(t, true);
  const open = mode => notify(page, 'desktop-panel', mode);
  const focused = id => page.waitForFunction(id => document.activeElement.id === id, id);
  await open('explore');
  await page.locator('#say.show').waitFor();
  assert.match(await page.locator('#say').innerText(), /自由探索/);
  await page.evaluate(() => window.pet.receive({type: 'exploration_state', enabled: true}));
  await open('chat');
  await focused('chat-input');
  await page.keyboard.type('draft');
  await open('todo');
  await focused('todo-input');
  await page.keyboard.type('task');
  await page.locator('#todo-history').click();
  await open('todo');
  await focused('todo-input');
  assert.equal(await page.locator('#todo-input').inputValue(), 'task');
  await open('explore');
  await focused('explore-goal');
  await page.keyboard.type('goal');
  await open('chat');
  await focused('chat-input');
  assert.equal(await page.locator('#chat-input').inputValue(), 'draft');
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => document.querySelector('#stage').inert && calls.some(c => c.method === 'panel_input' && !c.args[0]));
  assert.equal(await page.locator('#explore-goal').inputValue(), 'goal');
});

test('panel menu: shadows fit and mouse-opened chat protects typing until Escape', async t => {
  const page = await panelPage(t);
  await notify(page, 'desktop-anchor', {x:130, y:600});
  await page.locator('#pet').click();
  const room = await page.locator('#orb-chat').evaluate(el =>
    el.parentElement.getBoundingClientRect().bottom - el.getBoundingClientRect().bottom);
  assert.ok(room >= 3, `only ${room}px for the 3px bottom shadow`);
  await page.locator('#orb-chat').click();
  const protectedInput = () => page.evaluate(() => calls.filter(c => c.method === 'panel_open').at(-1).args[0]);
  assert.equal(await protectedInput(), true);
  await page.keyboard.press('Escape');
  assert.equal(await protectedInput(), false);
});

test('panel layout: both edges, above and below, with the pet anchor fixed', async t => {
  const page = await panelPage(t);
  await page.evaluate(() => window.pet.receive({type: 'exploration_state', enabled: true}));
  for (const [x, y, side] of [[55, 168, 'below'], [205, 190, 'below'], [205, 590, 'above'], [55, 600, 'above']]) {
    await notify(page, 'desktop-anchor', {x, y});
    for (const mode of ['chat', 'todo', 'explore']) {
      await notify(page, 'desktop-panel', mode);
      await page.waitForFunction(mode => document.querySelector('#stage').dataset.mode === mode, mode);
      const box = await page.locator('#' + mode).evaluate(el => [el.offsetLeft + el.offsetParent.offsetLeft, el.offsetTop, el.offsetWidth, el.offsetHeight]);
      assert.ok(box[0] >= 12 && box[0]+box[2] <= 248 && box[1] >= 12 && box[1]+box[3] <= 588, `${mode}: ${box}`);
      assert.equal(await page.locator('#stage').getAttribute('data-side'), side);
      const pointsDown = await page.locator('#stage').evaluate(el =>
        new DOMMatrix(getComputedStyle(el, '::after').transform).a > 0);
      assert.equal(pointsDown, side === 'above');
      const pet = await page.locator('#pet').boundingBox();
      assert.equal(pet.x + pet.width / 2, x);
      assert.equal(pet.y + pet.height + 24, y);
    }
    await page.keyboard.press('Escape');
    await page.locator('#pet').click();
    await page.evaluate(() => window.pet.receive({type:'notice', parts:[{kind:'text',text:'边缘气泡'.repeat(60)}]}));
    for (const selector of ['.pet-menu', '#say', '#pet-lock']) {
      const box = await page.locator(selector).boundingBox();
      assert.ok(box.x >= 12 && box.x + box.width <= 248 && box.y >= 12 && box.y + box.height <= 588,
        `${selector}: ${JSON.stringify(box)}`);
    }
  }
  await page.locator('#pet-lock').click();
  await notify(page, 'desktop-panel', 'chat');
  await page.waitForFunction(() => document.activeElement.id === 'chat-input');
  assert.equal(await page.locator('#stage').getAttribute('data-locked'), 'true');
});

test('pet: a newer event wins at startup, speech survives, draft and drag restore', async t => {
  const page = await pageFor(t);
  await page.goto(url('pet/index.html'));
  await page.waitForFunction(() => !!window.resolveRead);
  await notify(page, 'desktop-game-mode', true);
  await page.evaluate(() => window.resolveRead(false));
  await page.waitForFunction(() => calls.some(call => call.method === 'ready'));
  const stage = page.locator('#stage');
  await page.evaluate(() => {
    window.pet.openChat();
    window.pet.receive({type: 'notice', parts: [{kind: 'text', text: '游戏内发言'}]});
  });
  assert.equal(await stage.getAttribute('data-mode'), 'idle');
  assert.equal(await page.locator('#say').innerText(), '游戏内发言');
  await notify(page, 'desktop-game-mode', false);
  await page.evaluate(() => window.pet.openChat());
  const input = page.locator('#chat-input');
  await input.fill('unsent');
  await notify(page, 'desktop-game-mode', true);
  assert.equal(await input.isVisible(), false);
  assert.equal(await page.locator('#pet-lock').isVisible(), false);
  await notify(page, 'desktop-game-mode', false);
  await page.evaluate(() => window.pet.openChat());
  assert.equal(await input.inputValue(), 'unsent');
  await input.press('Escape');
  const pet = page.locator('#pet');
  await pet.hover();
  await page.mouse.down();
  await page.waitForFunction(() => calls.some(call => call.method === 'drag_begin'));
  await notify(page, 'desktop-game-mode', true);
  await page.waitForFunction(() => calls.some(call => call.method === 'drag_end'));
  assert.equal(await pet.evaluate(el => el.hasPointerCapture(1)), false);
  await page.mouse.up();
  assert.equal(await page.evaluate(() => calls.some(call => ['clicked', 'send'].includes(call.method))), false);
});

test('browser and non-Windows pet ignore Windows game-mode events', async t => {
  for (const native of [false, true]) {
    const page = await pageFor(t, native, 'MacIntel');
    await page.goto(url('pet/index.html'));
    await notify(page, 'desktop-game-mode', true);
    await page.evaluate(() => window.pet.openChat());
    assert.equal(await page.locator('#chat-input').isVisible(), true);
    assert.equal(await page.evaluate(() => window.calls?.some(call => call.command === 'preferences_call') ?? false), false);
  }
});

test('recreated Windows pet applies saved mode before ready and keeps native paint regions', async t => {
  const page = await pageFor(t);
  await page.goto(url('pet/index.html'));
  await page.waitForFunction(() => !!window.resolveRead);
  await page.evaluate(() => window.pet.openChat());
  assert.equal(await page.locator('#stage').getAttribute('data-mode'), 'idle');
  assert.equal(await page.evaluate(() => calls.some(call => call.method === 'ready')), false);
  await page.evaluate(() => window.resolveRead(true));
  await page.waitForFunction(() => calls.some(call => call.method === 'ready'));
  await page.evaluate(async () => {
    await window.petSkin.install({id: 'builtin', canvas: {
      width: 150, height: 107, anchor: [75, 107], bubble_anchor: [75, 0], hitbox: [0, 0, 150, 107],
    }});
    window.pet.receive({type: 'notice', parts: [{kind: 'text', text: '仍可见'}]});
  });
  assert.equal(await page.locator('#builtin-pet').isVisible(), true);
  assert.equal(await page.locator('#say').isVisible(), true);
  await page.waitForFunction(() => {
    const regions = calls.filter(call => call.method === 'region').at(-1)?.args[0] || [];
    return ['pet', 'say'].every(id => {
      const box = document.getElementById(id).getBoundingClientRect();
      const cx = box.x + box.width / 2, cy = box.y + box.height / 2;
      return regions.some(([x, y, w, h]) => cx >= x && cy >= y && cx < x + w && cy < y + h);
    });
  });
  await page.evaluate(() => window.pet.openChat());
  assert.equal(await page.locator('#chat-input').isVisible(), false);
});
