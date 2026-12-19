// Drives the real background.js with stubbed extension APIs and a fetch whose
// replies the test releases one at a time, in any order, to pin the toolbar
// badge's behaviour.  Run under EXT_NAMESPACE=browser (Firefox: MV2 page,
// setInterval) or chrome (MV3 service worker, chrome.alarms).
const fs = require('fs'), vm = require('vm'), path = require('path');
const SRC = path.join(__dirname, '..', '..', 'ext', 'shared', 'background.js');
const NAMESPACE = process.env.EXT_NAMESPACE || 'browser';

const settle = () => new Promise(r => setImmediate(r));

async function load() {
  const badge = { text: '', color: null, title: null };
  const listeners = {};
  const ev = name => ({ addListener: fn => { listeners[name] = fn; } });
  const alarms = new Set();
  const intervals = new Map();
  const pending = [];
  let nextTimer = 1;

  const action = {
    enable() {}, disable() {},
    setBadgeText: o => { badge.text = o.text; },
    setBadgeBackgroundColor: o => { badge.color = o.color; },
    setTitle: o => { badge.title = o.title; },
  };
  const menus = { create() {}, onClicked: ev('menus.onClicked') };
  const api = {
    tabs: { onUpdated: ev('tabs.onUpdated'), onActivated: ev('tabs.onActivated'),
            query: () => Promise.resolve([]), get: () => Promise.resolve({}) },
    storage: { local: { get: () => Promise.resolve({}) } },
    runtime: { onMessage: ev('runtime.onMessage') },
    notifications: { create() {} },
    alarms: { create: n => { alarms.add(n); }, clear: n => { alarms.delete(n); },
              onAlarm: ev('alarms.onAlarm') },
  };
  if (NAMESPACE === 'browser') { api.browserAction = action; api.menus = menus; }
  else                         { api.action = action; api.contextMenus = menus; }

  const ctx = {
    console,
    fetch: (url, opts) => new Promise((resolve, reject) => {
      pending.push({
        url, opts,
        reply: body => resolve({ ok: true, status: 200, json: () => Promise.resolve(body) }),
        fail:  () => reject(new Error('timed out')),
      });
    }),
    setInterval: fn => { const id = nextTimer++; intervals.set(id, fn); return id; },
    clearInterval: id => { intervals.delete(id); },
    setTimeout: () => 0, clearTimeout() {},
    AbortController: class { constructor() { this.signal = null; } abort() {} },
    AbortSignal: { timeout: () => null },
  };
  if (NAMESPACE === 'chrome') {
    // A service worker: `globalThis instanceof ServiceWorkerGlobalScope`.
    ctx.ServiceWorkerGlobalScope = class { static [Symbol.hasInstance]() { return true; } };
  }
  ctx[NAMESPACE] = api;
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(SRC, 'utf8'), ctx);
  await settle();

  return {
    badge, pending,
    polling: () => NAMESPACE === 'chrome' ? alarms.size > 0 : intervals.size > 0,
    tick: async () => { for (const fn of [...intervals.values()]) fn();
                        if (alarms.size) listeners['alarms.onAlarm']({ name: [...alarms][0] });
                        await settle(); },
    message: async msg => { listeners['runtime.onMessage'](msg); await settle(); },
    // The i-th /progress request; a no-op stand-in if it was never made, so
    // one failed check doesn't hide the rest.
    req: i => pending.filter(p => p.url.endsWith('/progress'))[i]
              || { reply() {}, fail() {} },
  };
}

const idle = (o = {}) => ({ ok: true, depth: 0, failures: 0, recent: [], queued: [], ...o });

let failures = 0;
function check(label, cond, detail = '') {
  if (cond) console.log(`ok   [${NAMESPACE}] ${label}`);
  else { failures++; console.log(`FAIL [${NAMESPACE}] ${label} ${detail}`); }
}

(async () => {
  // Work already queued when the background starts: the badge shows it and
  // keeps polling.  It used to set the count once and never look again, so
  // the number stayed after the queue had drained.
  {
    const bg = await load();
    bg.req(0).reply(idle({ depth: 2 }));
    await settle();
    check('startup shows the queue', bg.badge.text === '2', JSON.stringify(bg.badge));
    check('startup with work keeps polling', bg.polling());
    await bg.tick();
    bg.req(1).reply(idle());
    await settle();
    check('drained queue clears the badge', bg.badge.text === '', JSON.stringify(bg.badge));
    check('polling stops when idle', !bg.polling());
  }

  // Replies arriving out of order.  Polls are a second apart but may take
  // two, so an old "2 queued" can land after the "0" that cleared the badge.
  {
    const bg = await load();
    bg.req(0).reply(idle());
    await settle();
    await bg.message({ type: 'job-queued' });     // poll A
    await bg.tick();                               // poll B
    const a = bg.req(1), b = bg.req(2);
    b.reply(idle());
    await settle();
    a.reply(idle({ depth: 2 }));
    await settle();
    check('a stale reply does not bring the count back', bg.badge.text === '', JSON.stringify(bg.badge));
    check('nor restart polling', !bg.polling());
  }

  // A slow server: each reply is overtaken by the next request, but replies
  // still apply in order.  Discarding every superseded reply would freeze it.
  {
    const bg = await load();
    bg.req(0).reply(idle());
    await settle();
    await bg.message({ type: 'job-queued' });
    await bg.tick();
    const a = bg.req(1), b = bg.req(2);
    a.reply(idle({ depth: 3 }));
    await settle();
    check('an overtaken reply still applies in order', bg.badge.text === '3', JSON.stringify(bg.badge));
    b.reply(idle({ depth: 1 }));
    await settle();
    check('and the next one after it', bg.badge.text === '1', JSON.stringify(bg.badge));
  }

  // A stale failure (timeout) must not clear what a newer reply showed.
  {
    const bg = await load();
    bg.req(0).reply(idle());
    await settle();
    await bg.message({ type: 'job-queued' });
    await bg.tick();
    const a = bg.req(1), b = bg.req(2);
    b.reply(idle({ depth: 2 }));
    await settle();
    a.fail();
    await settle();
    check('a stale timeout does not clear the badge', bg.badge.text === '2', JSON.stringify(bg.badge));
    check('nor stop polling', bg.polling());
  }

  // Failed labels: red, and the tooltip says what the number means.
  {
    const bg = await load();
    bg.req(0).reply(idle({ failures: 2, recent: [{ state: 'error', error: 'x' }] }));
    await settle();
    check('failures show as a red count', bg.badge.text === '2' && bg.badge.color === '#e06060',
          JSON.stringify(bg.badge));
    check('the tooltip says they failed', /2 labels failed/.test(bg.badge.title || ''),
          JSON.stringify(bg.badge));
    await bg.message({ type: 'refresh-badge' });  // the popup dismissed them
    bg.req(1).reply(idle());
    await settle();
    check('dismissed failures clear the badge', bg.badge.text === '', JSON.stringify(bg.badge));
    check('and the tooltip', bg.badge.title === 'Print Label', JSON.stringify(bg.badge));
  }

  {
    const bg = await load();
    bg.req(0).reply(idle({ depth: 1 }));
    await settle();
    check('queue tooltip', /1 label in the queue/.test(bg.badge.title || ''), JSON.stringify(bg.badge));
  }

  process.exit(failures ? 1 : 0);
})();
