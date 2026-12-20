(() => {
  'use strict';
  const mode = document.querySelector('#mode');
  const reset = document.querySelector('#reset');
  const rows = new Map();
  let snapshot = null;
  let revision = 0;
  let busy = false;
  let recording = null;
  let candidate = null; // null while collecting; an empty array means a recording error.

  const actions = {
    gameMode: '切换游戏模式', visibility: '显示／隐藏桌宠', settings: '打开桌宠设置',
    chat: '打开聊天', todo: '打开待办', explore: '打开探索',
  };
  const verbs = { edit: '编辑', clear: '清除', confirm: '确认', cancel: '取消' };
  for (const [action, label] of Object.entries(actions)) {
    const row = document.querySelector('#binding').content.firstElementChild.cloneNode(true);
    row.dataset.action = action;
    row.querySelector('.action').textContent = label;
    for (const button of row.querySelectorAll('button')) {
      const op = button.dataset.op;
      button.title = verbs[op] + '：' + label;
      button.setAttribute('aria-label', button.title);
      button.addEventListener('click', () => edit(action, op));
    }
    rows.set(action, row);
    document.querySelector('#bindings').append(row);
  }

  function render() {
    mode.setAttribute('aria-checked', String(snapshot?.gameMode === true));
    const unavailable = !!snapshot?.shortcutError;
    document.querySelector('#shortcut-status').textContent = snapshot?.shortcutError || '';
    mode.disabled = !snapshot || busy || recording !== null;
    reset.disabled = mode.disabled || unavailable;
    for (const [action, row] of rows) {
      const editing = recording === action;
      const keys = editing ? candidate : snapshot?.bindings[action];
      const display = row.querySelector('.keys');
      if (keys?.length) {
        display.replaceChildren(...keys.map(({label}) => {
          const cap = document.createElement('kbd');
          cap.textContent = label;
          return cap;
        }));
      } else {
        display.textContent = editing ? (candidate === null ? '等待按键…' : '') : snapshot ? '未绑定' : '';
      }
      for (const button of row.querySelectorAll('button')) {
        const op = button.dataset.op;
        button.hidden = editing !== (op === 'confirm' || op === 'cancel');
        button.disabled = unavailable || busy || !snapshot || (recording !== null && !editing)
          || (op === 'confirm' && !candidate?.length) || (op === 'clear' && !keys?.length);
      }
    }
  }

  async function call(method, args, errorField) {
    busy = true;
    errorField.textContent = '';
    render();
    const started = revision;
    try {
      const result = await window.__TAURI_INTERNALS__.invoke('preferences_call', {method, args});
      // An event may have published a newer snapshot while the response was in transit.
      if (started === revision) snapshot = result;
      return true;
    } catch (error) {
      errorField.textContent = String(error.message || error);
      return false;
    } finally {
      busy = false;
      render();
    }
  }

  function focusReview() {
    if (busy || recording === null || candidate === null) return;
    const op = candidate.length ? 'confirm' : 'cancel';
    rows.get(recording).querySelector(`[data-op=${op}]`).focus();
  }

  async function edit(action, op) {
    const error = rows.get(action).querySelector('.error');
    if (op === 'edit') {
      recording = action;
      candidate = null;
      if (!await call('begin_record', [], error)) recording = null;
    } else if (op === 'cancel') {
      if (await call('cancel_record', [], error)) recording = null;
    } else {
      const codes = op === 'clear' ? [] : candidate.map(key => key.code);
      if (await call('bind', [action, codes], error)) recording = null;
    }
    render();
    if (recording === null) rows.get(action).querySelector('[data-op=edit]').focus();
    else focusReview();
  }

  window.addEventListener('desktop-preferences', ({detail}) => {
    revision++;
    snapshot = detail;
    render();
  });
  window.addEventListener('desktop-keys', ({detail: {keys, error}}) => {
    if (recording === null) return;
    candidate = error ? [] : keys;
    rows.get(recording).querySelector('.error').textContent = error || '';
    render();
    focusReview();
  });
  // Raw Input owns the chord. Enter/Space/Tab must not also activate a focused control.
  for (const event of ['keydown', 'keyup']) {
    window.addEventListener(event, e => {
      if (recording !== null && candidate === null) e.preventDefault();
    }, true);
  }
  mode.addEventListener('click', () => call('game_mode', [!snapshot.gameMode], document.querySelector('#mode-error')));
  reset.addEventListener('click', () => call('reset', [], document.querySelector('#keys-error')));
  void call('get', [], document.querySelector('#load-error'));
})();
