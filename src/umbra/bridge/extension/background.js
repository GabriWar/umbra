// Thin executor for umbra.bridge.host: runs what the native host asks for and
// forwards chrome.debugger events back. All CDP session logic is in the host.
const HOST = 'com.umbra.bridge';
const CHUNK = 8_000_000; // Chrome caps one extension → host message at 64 MiB
const COLORS = ['blue', 'red', 'yellow', 'green', 'pink', 'purple', 'cyan', 'orange'];

let port = null;
let partial = '';
const attached = new Set();

const post = (msg) => {
  if (!port) return;
  const text = JSON.stringify(msg);
  for (let i = 0; i < text.length; i += CHUNK) {
    port.postMessage({ part: text.slice(i, i + CHUNK), last: i + CHUNK >= text.length });
  }
};

const info = (t) => ({ tabId: t.id, url: t.url || t.pendingUrl || '', title: t.title || '', active: t.active });

const group = async (tab, title) => {
  const [found] = await chrome.tabGroups.query({ windowId: tab.windowId, title });
  if (found) {
    await chrome.tabs.group({ groupId: found.id, tabIds: [tab.id] });
    return;
  }
  const id = await chrome.tabs.group({ tabIds: [tab.id], createProperties: { windowId: tab.windowId } });
  const hash = [...title].reduce((h, c) => (h * 31 + c.charCodeAt(0)) >>> 0, 0);
  await chrome.tabGroups.update(id, { title, color: COLORS[hash % COLORS.length] });
};

const reloaded = (tabId) => new Promise((resolve) => {
  const done = () => {
    clearTimeout(timer);
    chrome.tabs.onUpdated.removeListener(onUpdated);
    resolve();
  };
  const onUpdated = (id, { status }) => {
    if (id === tabId && status === 'complete') done();
  };
  const timer = setTimeout(done, 15_000);
  chrome.tabs.onUpdated.addListener(onUpdated);
  chrome.tabs.reload(tabId).catch(done);
});

const ops = {
  cdp: ({ tabId, method, params }) => chrome.debugger.sendCommand({ tabId }, method, params || {}),
  tabs: async () => (await chrome.tabs.query({})).map(info),
  async open({ title }) {
    // Background tab: never steal focus from what the user is doing.
    const windows = await chrome.windows.getAll({ windowTypes: ['normal'] });
    const tab = windows.length
      ? await chrome.tabs.create({ url: 'about:blank', active: false })
      : (await chrome.windows.create({ url: 'about:blank' })).tabs[0];
    await group(tab, title);
    return info(tab);
  },
  async attach({ tabId }) {
    if (attached.has(tabId)) return;
    // Memory Saver unloaded it: there is no page to debug until it reloads, and
    // Chrome won't lay it out until it is shown once. Flip to it and back.
    const { discarded, windowId } = await chrome.tabs.get(tabId);
    if (discarded) {
      await reloaded(tabId);
      const [shown] = await chrome.tabs.query({ windowId, active: true });
      await chrome.tabs.update(tabId, { active: true });
      await new Promise((resolve) => setTimeout(resolve, 200));
      await chrome.tabs.update(shown.id, { active: true });
    }
    await chrome.debugger.attach({ tabId }, '1.3');
    attached.add(tabId);
  },
  async detach({ tabId }) {
    if (attached.delete(tabId)) await chrome.debugger.detach({ tabId });
  },
  close: ({ tabId }) => chrome.tabs.remove(tabId),
  async activate({ tabId }) {
    const tab = await chrome.tabs.update(tabId, { active: true });
    await chrome.windows.update(tab.windowId, { focused: true });
  },
};

const run = async ({ id, op, args }) => {
  try {
    post({ id, result: (await ops[op](args)) ?? {} });
  } catch (e) {
    post({ id, error: e?.message || String(e) });
  }
};

const connect = () => {
  if (port) return;
  port = chrome.runtime.connectNative(HOST);
  partial = '';
  port.onMessage.addListener(({ part, last }) => {
    partial += part;
    if (!last) return;
    const text = partial;
    partial = '';
    run(JSON.parse(text));
  });
  port.onDisconnect.addListener(() => {
    const why = chrome.runtime.lastError?.message || 'host exited';
    port = null;
    // Nobody is left to answer paused requests or dialogs: let go of the tabs.
    for (const tabId of attached) chrome.debugger.detach({ tabId }).catch(() => {});
    attached.clear();
    chrome.action.setBadgeText({ text: '!' });
    chrome.action.setTitle({ title: `umbra bridge: ${why}` });
  });
  chrome.action.setBadgeText({ text: '' });
  chrome.action.setTitle({ title: 'umbra bridge: ready' });
};

chrome.debugger.onEvent.addListener((source, method, params) => {
  if (source.tabId && !source.sessionId) post({ event: 'cdp', tabId: source.tabId, method, params });
});
chrome.debugger.onDetach.addListener((source, reason) => {
  if (attached.delete(source.tabId)) post({ event: 'detached', tabId: source.tabId, reason });
});
chrome.downloads.onChanged.addListener(async ({ id, state }) => {
  if (state?.current !== 'complete') return;
  const [item] = await chrome.downloads.search({ id });
  if (item) post({ event: 'download', urls: [item.url, item.finalUrl], path: item.filename });
});

// An open native port keeps this worker alive; the alarm revives it after the
// host dies or Chrome restarts.
chrome.alarms.create('connect', { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(connect);
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
connect();
