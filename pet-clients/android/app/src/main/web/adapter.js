/* Translate the existing desktop bridge into Android's narrow native API. */
(() => {
  const native = window.__androidChannel.invoke;
  const id = () => crypto.randomUUID().replaceAll('-', '');
  const request = (method, path, payload = null) => native('request', {method, path, payload});
  const event = (type, args = {}) => native('event', {type, ...args});
  const todo = (action, args = {}) => request('POST', '/todos', {action, ...args, ...(action === 'list' ? {} : {request_id: id()})});
  const MAX_SKIN_CACHE_BYTES = 64 * 1024 * 1024;
  const MAX_SKIN_CACHE_ENTRIES = 64;
  const skinCache = new Map();
  const skinPending = new Map();
  let skinCacheBytes = 0;

  function readSkinCache(digest) {
    if (!skinCache.has(digest)) return null;
    const cached = skinCache.get(digest);
    skinCache.delete(digest);
    skinCache.set(digest, cached);
    return cached;
  }

  function writeSkinCache(digest, url) {
    if (url.length > MAX_SKIN_CACHE_BYTES) return;
    if (skinCache.has(digest)) {
      skinCacheBytes -= skinCache.get(digest).length;
      skinCache.delete(digest);
    }
    while (skinCache.size >= MAX_SKIN_CACHE_ENTRIES || (skinCache.size > 0 && skinCacheBytes + url.length > MAX_SKIN_CACHE_BYTES)) {
      const oldestKey = skinCache.keys().next().value;
      skinCacheBytes -= skinCache.get(oldestKey).length;
      skinCache.delete(oldestKey);
    }
    skinCache.set(digest, url);
    skinCacheBytes += url.length;
  }

  async function loadSkinAsset(digest, prefetch, cacheOnly) {
    if (typeof digest !== 'string' || !/^[a-f0-9]{64}$/.test(digest)) throw new Error('无效皮肤资源 ID');
    const cached = readSkinCache(digest);
    if (cached !== null) return prefetch ? null : cached;
    if (cacheOnly) throw new Error('本机没有该皮肤图片');
    if (!skinPending.has(digest)) {
      const task = request('GET', '/skins/assets/' + digest).then(data => {
        const url = data?.data_url;
        if (typeof url !== 'string' || !/^data:image\/(?:png|webp);base64,/.test(url)) {
          throw new Error('无效皮肤资源响应');
        }
        writeSkinCache(digest, url);
        return url;
      }).finally(() => {
        skinPending.delete(digest);
      });
      skinPending.set(digest, task);
    }
    const url = await skinPending.get(digest);
    return prefetch ? null : url;
  }

  window.__TAURI_INTERNALS__.invoke = async (command, payload) => {
    if (command !== 'pet_call') return native(command, payload);
    const {method, args: a} = payload;
    switch (method) {
      case 'send': {
        if (!/^[a-f0-9]{32}$/.test(a[0])) throw new Error('无效请求 ID');
        const result = await request('POST', '/chat/' + a[0], {text: a[1], images: a[2]});
        window.pet.receive({type:'accepted', request_id:a[0], message_id:result.message_id}); return result;
      }
      case 'todos': return (await todo('list', {include_completed:!!a[0]})).items.filter(item => !a[0] || item.status === 'completed');
      case 'todo_image': {
        if (!/^[a-f0-9]{64}$/.test(a[0])) throw new Error('无效图片 ID');
        return (await request('GET', '/todos/images/' + a[0])).data_url;
      }
      case 'skin_asset': return loadSkinAsset(a[0], Boolean(a[1]), Boolean(a[2]));
      case 'add_todo': return (await todo('add', {text:a[0], options:a[1]})).item;
      case 'update_todo': return (await todo('update', {todo_id:a[0], text:a[1], options:a[2]})).item;
      case 'done_todo': return todo('complete', {todo_id:a[0]});
      case 'clicked': return event('clicked');
      case 'history': return event('history', {cursors:a[0], request_id:a[1]});
      case 'refresh_buttons': return event('buttons_refresh');
      case 'click_button': return event('button_click', {plugin_id:a[0], button_id:a[1], action_id:a[2]});
      case 'exploration_tasks': return event('exploration_tasks', {task_id:a[0], request_id:a[1]});
      case 'explore': return event('explore', {goal:a[0]});
      case 'screen_action': throw new Error('Android 版暂不支持自动读屏');
      default: return native('pet_call', payload);
    }
  };
  // Focus belongs to the floating window only while editing; Back/outside releases it again.
  document.addEventListener('focusin', event => {
    if (event.target.matches('input,textarea,[contenteditable=true]')) native('focus', {editing:true}).catch(console.error);
  });
})();
