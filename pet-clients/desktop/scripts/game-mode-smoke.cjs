'use strict';

const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');
const { setTimeout: delay } = require('node:timers/promises');
const { HostFixture, launch, connectClient } = require('./smoke.cjs');

async function settingsSmoke(app, request, dir, body) {
  const chord = (keys, settingsTitle) => request({op:'chord', keys, settingsTitle});
  await chord([0xa2,0xa4,0x78]); // Left Ctrl+Alt+F9 from the foreground game.
  let settings;
  for (let i = 0; i < 160 && !settings; i++) {
    settings = app.pages().find(p => new URL(p.url()).pathname === '/settings/settings.html');
    if (!settings) await delay(50);
  }
  if (!settings) throw new Error('No settings page. Targets: ' + app.pages().map(p => p.url()).join(', ')
    + '; native: ' + JSON.stringify(await request({op:'windows'})) + '; ' + app.output().slice(-2000));
  const title = await settings.title(), keys = [0x4a,0x4b]; // J+K, no modifiers.
  // Force the atomic settings write to fail in this isolated profile.
  const blocked = path.join(dir, 'settings', 'settings.json.tmp');
  const original = await request({op:'sample'});
  await fs.mkdir(blocked);
  try {
    await settings.locator('#mode').click();
    await settings.locator('#mode-error:not(:empty)').waitFor();
    assert.equal(await settings.locator('#mode').isChecked(), true);
    assert.equal((await request({op:'sample'})).exStyle, original.exStyle);
    console.log('Failed settings write preserved game mode and native styles.');
  } finally { await fs.rmdir(blocked); }
  const clear = settings.locator('[data-op="clear"]');
  assert.equal(await clear.count(), 6);
  for (const button of await clear.all()) await button.click();
  await settings.locator('#bindings kbd').first().waitFor({state:'detached'});
  const row = settings.locator('[data-action="visibility"]');
  await row.locator('[data-op="edit"]').click();
  await row.locator('[data-op="cancel"]').click();
  await row.locator('[data-op="edit"]').click();
  await settings.waitForFunction(() => !document.querySelector('[data-action="visibility"] [data-op="cancel"]').disabled);
  await chord(keys, title);
  await row.locator('kbd').nth(1).waitFor();
  assert.deepEqual(await row.locator('kbd').allTextContents(), ['J','K']);
  assert.equal(await settings.evaluate(() => document.activeElement.dataset.op), 'confirm');
  await chord([0x0d], title);
  await row.locator('[data-op="edit"]').waitFor();
  const saved = JSON.parse(await fs.readFile(path.join(dir,'settings','settings.json'), 'utf8'));
  assert.deepEqual(saved.desktopPreferences.bindings.visibility, [0x24,0x25]);
  console.log('Settings: Ctrl+Alt+F9 opened; cleared all bindings, cancelled, then recorded and saved J+K.');
  await chord([0xa4,0x73], title); // Alt+F4 closes only the verified settings HWND.
  const start = await request({op:'focusGame'});
  assert.ok(start.focused && start.petVisible);
  await visibilityCycle(request, keys, body);
}

async function visibilityCycle(request, keys, body) {
  const start = await request({op:'sample'});
  assert.ok(start.focused && start.petVisible, 'visibility cycle requires visible pet and foreground game');
  for (const visible of [false,true]) {
    const name = visible ? 'show' : 'hide';
    const state = await request({op:'chord', keys, body});
    console.log(name, JSON.stringify({visible:state.petVisible, focused:state.focused,
      focusLosses:state.events.LostFocus-start.events.LostFocus, pixels:state.body.pixels,
      bodyHit:state.body.hit, game:state.game, exStyle:state.exStyle}));
    assert.equal(state.petVisible, visible, name);
    assert.ok(state.focused && state.events.LostFocus === start.events.LostFocus, name + ' stole focus');
    assert.ok(visible ? state.body.pixels[0] >= 100 : state.body.pixels[3] >= body.w*body.h*.9, name + ' paint');
  }
  const shown = await request({op:'input', body});
  assert.equal(shown.body.hit, shown.game, 'shown pet body intercepts native hit: ' + JSON.stringify(shown));
  assert.deepEqual(shown.body.received, [1,1,120], 'shown pet body intercepts mouse input');
  assert.ok(shown.focused && shown.events.LostFocus === start.events.LostFocus, 'input after show stole focus');
  console.log('After show: painted body hits game HWND', shown.game, 'and delivered', shown.body.received);
}

async function skinAtEdge(pet) {
  const dir = path.resolve(__dirname, '../../../src/desktop_pet/presets/orange_sprout');
  const skin = JSON.parse(await fs.readFile(path.join(dir, 'skin.json'), 'utf8'));
  const frame = skin.animations.idle.sequence[0];
  skin.states = {idle:'idle'};
  skin.animations = {idle:{sequence:[frame], duration_ms:frame.duration_ms}};
  skin.resources = {[frame.file]:'data:image/webp;base64,' + await fs.readFile(path.join(dir, frame.file), 'base64')};
  await pet.evaluate(skin => window.petSkin.install(skin), skin);
  await pet.waitForFunction(() => {
    const {left, top, right, bottom} = document.querySelector('#skin-canvas').getBoundingClientRect();
    return left >= -1 && top >= -1 && right <= innerWidth + 1 && bottom <= innerHeight + 1;
  });
  await pet.evaluate(() => window.petSkin.install({id:'builtin', animations:{}, canvas:{
    width:150, height:107, anchor:[75,107], bubble_anchor:[75,0], hitbox:[0,0,150,107],
  }}));
  console.log('220 × 240 skin stays inside the native viewport after switching near the edge.');
}

async function run() {
  assert.equal(process.platform, 'win32');
  assert.ok(process.env.PET_EXECUTABLE, 'Set PET_EXECUTABLE to the Windows binary under test');
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'pet-game-smoke-'));
  const host = new HostFixture(), errors = [];
  let app, game, ended, request;
  try {
    await host.start();
    if (process.argv.includes('--panels-only')) {
      // Bind the same physical 7 key used for text input to hide/show in the isolated profile.
      await fs.mkdir(path.join(dir, 'settings'));
      await fs.writeFile(path.join(dir, 'settings', 'settings.json'), JSON.stringify({
        clients: {}, server:'', botId:'', botName:'',
        desktopPreferences: {gameMode:false, bindings:{visibility:[0x08], gameMode:[0x1d,0x38,0x22]}},
      }));
    }
    app = await launch(dir, errors);
    const { pet } = await connectClient(app, host, true);
    const mode = enabled => pet.waitForFunction(on =>
      document.querySelector('#stage').hasAttribute('data-game-mode') === on, enabled, {timeout: 4000});
    await mode(false);
    await pet.locator('#builtin-pet').waitFor();
    const viewport = await pet.evaluate(() => [innerWidth,innerHeight].map(n => String(Math.round(n*devicePixelRatio))));
    game = spawn('powershell.exe', ['-NoProfile', '-NonInteractive', '-STA', '-File',
      path.join(__dirname, 'game_window_smoke.ps1'), '-PetProcessId', String(app.child.pid),
      '-GameDirectory', dir, '-ViewportWidth', viewport[0], '-ViewportHeight', viewport[1]],
      { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    let stderr = '';
    game.stderr.setEncoding('utf8').on('data', s => { stderr += s; });
    ended = new Promise(resolve => game.once('close', resolve));
    const lines = readline.createInterface({input: game.stdout})[Symbol.asyncIterator]();
    async function line() {
      let timer;
      try {
        const {value, done} = await Promise.race([lines.next(), new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error('Native game timed out: ' + stderr)), 10000);
        })]);
        if (done) throw new Error('Native game exited: ' + stderr);
        return value;
      } finally { clearTimeout(timer); }
    }
    request = async cmd => {
      const tmp = path.join(dir, 'next.json');
      await fs.writeFile(tmp, JSON.stringify(cmd));
      await fs.rename(tmp, path.join(dir, 'command.json'));
      if (cmd.op !== 'quit') return JSON.parse(await line());
    };
    assert.equal(await line(), 'READY');
    const box = selector => pet.locator(selector).evaluate(el => {
      const r = el.getBoundingClientRect(), d = devicePixelRatio;
      return {x: Math.round(r.x*d), y: Math.round(r.y*d), w: Math.round(r.width*d), h: Math.round(r.height*d)};
    });
    if (process.argv.includes('--panels-only')) {
      await pet.waitForFunction(() => !!document.querySelector('#stage').dataset.side);
      await pet.evaluate(() => window.pet.receive({type:'exploration_state', enabled:true}));
      const chord = key => request({op:'chord', keys:[0xa2, 0xa4, key]});
      const visibilityKey = 0x37;
      const seven = petInput => request({op:'chord', keys:[visibilityKey], petInput});
      assert.equal((await seven(false)).petVisible, false);
      const panels = [[0x75, 'chat-input'], [0x76, 'todo-input'], [0x77, 'explore-goal'], [0x75, 'chat-input']];
      let draft = '';
      for (const [index, [key, id]] of panels.entries()) {
        if (key === 0x76) { await chord(0x47); await mode(true); }
        const opened = await chord(key);
        assert.ok(opened.petVisible, id);
        await pet.waitForFunction(id => document.activeElement.id === id && document.hasFocus(), id, {timeout:3000});
        const field = pet.locator('#' + id);
        const before = await field.inputValue();
        if (id === 'chat-input') assert.equal(before, draft);
        assert.equal((await seven(true)).petVisible, true, 'typing must not hide the pet');
        const after = await field.inputValue();
        assert.equal([...after].length, [...before].length + 1, id);
        assert.ok(after.includes(before), id);
        if (index === 0) {
          draft = after;
          const drag = await request({op:'dragPanel', body:await box('#builtin-pet')});
          console.log('Native horizontal position changes in 48 drag samples:', drag.moves);
          await pet.waitForFunction(() => document.querySelector('#stage').dataset.side === 'below', null, {timeout:3000});
          const input = await request({op:'sample', body:await box('#chat-input')});
          assert.equal(input.body.hit, input.pet, 'dragged chat must still accept clicks');
          assert.equal(await field.inputValue(), draft);
          console.log('Drag: chat flipped below, retained draft and native hit region.');
          await skinAtEdge(pet);
        }
        await request({op:'chord', keys:[0x1b], petInput:true});
        await pet.waitForFunction(() => document.querySelector('#stage').dataset.mode === 'idle');
        const state = await request({op:'sample', body:await box('#builtin-pet')});
        if (index > 0) assert.equal(state.body.hit, state.game);
        console.log('Native panel input and Esc passed:', id);
        if (index === 0) {
          const file = path.join(dir, 'settings', 'settings.json');
          const savedAnchor = async () => Object.values(JSON.parse(await fs.readFile(file, 'utf8')).clients)[0].anchor;
          const previous = await savedAnchor();
          const events = [];
          let received, timer;
          const pair = new Promise(resolve => { received = resolve; });
          const capture = raw => {
            const event = JSON.parse(raw);
            if (!['drag_started', 'drag_ended'].includes(event.type)) return;
            events.push(event);
            if (events.length === 2) received();
          };
          const socket = host.connection.ws;
          socket.on('message', capture);
          try {
            const hidden = await request({op:'dragPanel', body:await box('#builtin-pet'), hideKey:visibilityKey});
            assert.equal(hidden.petVisible, false);
            assert.notDeepEqual(await savedAnchor(), previous, 'hide must save the new anchor');
            await Promise.race([pair, new Promise((_, reject) => {
              timer = setTimeout(() => reject(new Error(`Missing drag events: ${JSON.stringify(events)}`)), 3000);
            })]);
            assert.deepEqual(events.map(event => event.type), ['drag_started', 'drag_ended']);
            assert.equal(events[0].gesture_id, events[1].gesture_id);
            console.log('Hide while dragging saved the anchor and delivered paired drag events.');
          } finally {
            clearTimeout(timer);
            socket.off('message', capture);
          }
        }
        await request({op:'focusGame'});
      }
      assert.equal((await seven(false)).petVisible, false, 'single-key shortcut must resume after Escape');
      assert.deepEqual(errors, []);
      return;
    }
    if (process.argv.includes('--visibility-only')) {
      const keys = [0xa2, 0xa4, 0x48], body = await box('#builtin-pet');
      // A hidden WebView may defer its IPC reply; the native shortcut must
      // still be able to show the window before that reply arrives.
      await pet.evaluate(() => {
        const original = window.__desktopPetDispatch;
        window.__desktopPetDispatch = message => {
          if (message.command.type === 'visibility' && !message.command.visible) {
            window.delayedHideAck = () => window.desktopPetBridge.commandResult(message.id, {});
            window.petSkin.visibility(false);
          } else {
            original(message);
          }
        };
      });
      for (const gameMode of [false,true]) {
        if (gameMode) { await request({op:'chord'}); await mode(true); }
        for (const visible of [false,true]) {
          const state = await request({op:'chord', keys, body});
          assert.equal(state.petVisible, visible, JSON.stringify({gameMode,visible,state}));
          assert.ok(state.focused, 'visibility change stole game focus');
          if (visible) assert.equal(state.body.hit, gameMode ? state.game : state.pet);
          assert.ok(visible ? state.body.pixels[0] > 100 : state.body.pixels[0] === 0, 'pet paint');
        }
        await pet.evaluate(() => window.delayedHideAck());
        console.log('Visibility round trip passed:', {gameMode});
        await request({op:'focusGame'});
      }
      return;
    }
    const before = await request({op:'sample', body:await box('#builtin-pet')});
    console.log('Before hotkey:', JSON.stringify(before));
    assert.ok(before.focused, 'game must own foreground at baseline');
    const control = await request({op:'control'});
    console.log('Uncovered game control:', JSON.stringify(control.control));
    assert.deepEqual(control.control.received, [1,1,120], 'game input fixture must work without overlay');
    assert.equal(control.control.hit, control.game);
    assert.equal(control.control.pixels[3], 256);
    await request({op:'chord'});
    await mode(true);
    await host.command('reply', {message_id:'borderless-smoke', parts:[{kind:'text', text:'Borderless speech pixel test'}]});
    await pet.locator('#say.show').getByText('Borderless speech pixel test', {exact:true}).waitFor();
    await delay(300);
    const on = await request({op:'input', body:await box('#builtin-pet'), speech:await box('#say')});
    console.log('Game mode on (orange/paper/ink/background):', JSON.stringify(on));
    await request({op:'chord'});
    await mode(false);
    await delay(150);
    const off = await request({op:'sample', body:await box('#builtin-pet')});
    console.log('Game mode off:', JSON.stringify(off));
    const checks = {
      petPaint: on.body.pixels[0] >= 100 && on.body.pixels[3] >= 50,
      speechPaint: on.speech.pixels[1] >= 100 && on.speech.pixels[2] >= 20,
      gameHit: on.body.hit === on.game && on.speech.hit === on.game,
      gameInput: [on.body,on.speech].every(p => p.received.join(',') === '1,1,120'),
      focus: on.focused && off.focused && off.events.LostFocus === 0,
      restoredPetHit: off.body.hit === off.pet,
    };
    assert.ok(Object.values(checks).every(Boolean), JSON.stringify(checks));
    await request({op:'chord'});
    await mode(true);
    const body = await box('#builtin-pet'), failures = [];
    for (const [label, check] of [
      ['default visibility', () => visibilityCycle(request, [0xa2,0xa4,0x48], body)],
      ['settings and rebound visibility', () => settingsSmoke(app, request, dir, body)],
    ]) {
      try { await check(); } catch (error) {
        console.error(label + ' FAIL:', error.message);
        failures.push(error);
      }
    }
    if (failures.length) throw new AggregateError(failures, 'Native acceptance failed');
    await mode(true);
    assert.deepEqual(errors, []);
    assert.deepEqual(host.failures, []);
    assert.deepEqual(app.backgroundErrors, []);
    console.log('PASS', JSON.stringify(checks));
  } finally {
    try {
      if (game && game.exitCode === null) {
        try {
          if (request) await request({op:'quit'});
          await Promise.race([ended, delay(1000)]);
        } finally {
          if (game.exitCode === null) game.kill();
          await ended;
        }
      }
    } finally {
      try { await app?.close(); } finally {
        try { await host.close(); } finally { await fs.rm(dir, {recursive:true, force:true, maxRetries:15, retryDelay:200}); }
      }
    }
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
