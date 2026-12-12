'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const {runInNewContext} = require('node:vm');

const ui = readFileSync(join(__dirname, '../overlay/update_ui.js'), 'utf8');
const stableLink = 'https://github.com/Justin-Ju-0413/AIUsageTracker-Desktop/releases/tag/v0.2.1';
const initialTime = Date.parse('2026-12-02T10:04:00Z');
const settle = () => new Promise(resolve => setImmediate(resolve));

class Node {
  constructor() {
    this.attributes = new Map();
    this.handlers = new Map();
    this.classList = {toggle() {}};
    this.hidden = true;
    this.open = false;
  }

  addEventListener(name, handler) { this.handlers.set(name, handler); }
  setAttribute(name, value) { this.attributes.set(name, value); }
  removeAttribute(name) { delete this[name]; }
  click() { if (!this.disabled) return this.handlers.get('click')?.(); }
  change() { if (!this.disabled) return this.handlers.get('change')?.(); }
  focus() { this.focused = true; }
  showModal() { this.open = true; }
  close() { this.open = false; this.handlers.get('close')?.(); }

  set innerHTML(_) { throw Error('Remote content must never be rendered as HTML'); }
}

function panel({search = '', enabled = true} = {}) {
  const backend = {
    status: {
      enabled, current: 'v0.2.0', available: 'v0.2.1', previous: 'v0.1.9', phase: 'idle',
      token: 'instance-1', autoCheck: true, lastChecked: '2026-12-02T10:03:45Z',
      releaseUrl: stableLink, notes: '<img src=x onerror=alert(1)>',
    },
    posts: [], reads: 0, reloads: 0, offline: false, postStatus: 202, postBody: {ok: true},
  };
  const nodes = new Map();
  const timers = new Map();
  let timer = 0;
  let now = initialTime;
  class Clock extends Date {
    static now() { return now; }
  }
  const get = name => {
    if (!nodes.has(name)) nodes.set(name, new Node());
    return nodes.get(name);
  };
  const window = {
    location: {search, reload: () => backend.reloads++},
    setTimeout(callback, delay) { timers.set(++timer, {callback, delay}); return timer; },
    clearTimeout(id) { timers.delete(id); },
  };
  const fetch = async (url, options) => {
    if (backend.offline) throw Error('connection refused');
    if (url === '/updates/status') {
      backend.reads++;
      return {ok: true, json: async () => structuredClone(backend.status)};
    }
    backend.posts.push({url, options, body: JSON.parse(options.body)});
    return {ok: backend.postStatus === 202, json: async () => backend.postBody};
  };

  runInNewContext(ui, {
    document: {getElementById: id => get(id.replace(/^update-/, ''))},
    window, fetch, Date: Clock, AbortSignal, URLSearchParams,
  });

  return {
    backend,
    get,
    delay: () => [...timers.values()].at(-1)?.delay,
    async tick(elapsed = 0) {
      now += elapsed;
      const next = [...timers.values()].at(-1);
      timers.clear();
      if (next) await next.callback();
    },
  };
}

test('demo skips updates entirely and standalone status leaves the entry hidden', async () => {
  const demo = panel({search: '?demo=1'});
  const standalone = panel({enabled: false});
  await settle();
  assert.equal(demo.backend.reads, 0);
  assert.equal(demo.get('entry').hidden, true);
  assert.equal(standalone.backend.reads, 1);
  assert.equal(standalone.get('entry').hidden, true);
});

test('update status shows versions and prints notes as text with a fixed release link', async () => {
  const {backend, get, tick} = panel();
  await settle();
  assert.equal(get('entry').hidden, false);
  assert.equal(get('installed').textContent, 'v0.2.0');
  assert.equal(get('available').textContent, 'v0.2.1');
  assert.equal(get('checked').dateTime, '2026-12-02T10:03:45Z');
  assert.equal(get('notes').textContent, backend.status.notes);
  assert.equal(get('release').href, stableLink);

  backend.status.releaseUrl = 'https://github.com/other/repo/releases/tag/v0.2.1';
  backend.status.installable = false;
  await tick();
  assert.equal(get('release').hidden, true);
  assert.equal(get('release').href, undefined);
  assert.equal(get('install').hidden, true);
  assert.match(get('status').textContent, /手动安装/);
});

test('a cached check is labeled and a failed refresh preserves the last successful time', async () => {
  const {backend, get, tick} = panel();
  await settle();
  const successful = backend.status.lastChecked;
  Object.assign(backend.status, {
    available: null, checkOutcome: 'current', checkCached: true, lastSuccessfulCheck: successful,
  });
  await tick();
  assert.match(get('status').textContent, /本机缓存/);
  assert.equal(get('success').hidden, true);

  Object.assign(backend.status, {
    checkOutcome: 'network-error', checkCached: false, phase: 'error', lastChecked: '2026-12-02T10:03:56Z',
  });
  await tick();
  assert.match(get('status').textContent, /未完成/);
  assert.equal(get('success').hidden, false);
  assert.equal(get('success-time').dateTime, successful);
  assert.equal(get('checked').dateTime, backend.status.lastChecked);
  assert.notEqual(get('success-time').textContent, get('checked').textContent);
});

test('installation waits for an explicit confirmation and a committed restart', async () => {
  const {backend, get, tick} = panel();
  await settle();
  get('entry').click();
  await settle();
  get('install').click();
  assert.equal(get('confirmation').hidden, false);
  assert.equal(get('cancel').focused, true);
  get('cancel').click();
  assert.equal(backend.posts.length, 0);
  get('install').click();
  await get('confirm').click();
  assert.equal(backend.posts[0].url, '/updates/install');
  assert.deepEqual(backend.posts[0].body, {version: 'v0.2.1'});
  assert.equal(backend.posts[0].options.method, 'POST');
  assert.equal(backend.posts[0].options.headers['X-Update-Token'], 'instance-1');
  assert.equal(get('check').disabled, true);

  backend.status.phase = 'downloading';
  await tick();
  backend.offline = true;
  await tick();
  assert.match(get('status').textContent, /重新连接/);
  backend.offline = false;
  Object.assign(backend.status, {current: 'v0.2.1', phase: 'restarting', token: 'instance-2'});
  await tick();
  assert.equal(backend.reloads, 0);
  backend.status.phase = 'idle';
  await tick();
  await tick();
  assert.equal(backend.reloads, 1);
});

test('a timeout labels a previous offer and shows separate manual and automatic deadlines', async () => {
  const {backend,get,tick,delay} = panel();
  const message = '读取 GitHub 更新信息超时，稍后可重试。';
  Object.assign(backend.status, {phase:'error',checkOutcome:'network-error', checkMessage:message,
    error:message, retryAt:initialTime/1000+2, nextAutoAt:initialTime/1000+900});
  await settle();
  assert.equal(get('error').hidden, true);
  assert.equal(get('status').textContent,message);
  assert.match(get('available').textContent,/上次成功检查/);
  assert.equal(get('next-time').dateTime,new Date(initialTime+900000).toISOString());
  assert.equal(get('check').disabled,true);
  assert.equal(delay(),2000);
  await tick(2000);
  assert.equal(get('check').disabled,false);
  assert.equal(get('retry').hidden,true);
  assert.equal(get('next').hidden,false);
  backend.status.autoCheck = false;
  await tick();
  assert.equal(get('next').hidden,true);
  Object.assign(backend.status,{checkOutcome:'invalid-manifest',checkMessage:null,error:'',available:null});
  await tick();
  assert.match(get('status').textContent,/清单未通过校验/);
  assert.equal(get('install').hidden,true);
  Object.assign(backend.status,{checkOutcome:'current',phase:'idle',autoCheck:true});
  await tick();
  assert.equal(get('next').hidden,true);
  assert.equal(get('status').textContent,'已是最新正式版。');
});

test('a manual-only release still explains the required action after a restart',async () => {
  const {backend,get}=panel();
  const message='当前发布包需要手动安装。';
  Object.assign(backend.status,{phase:'error',checkOutcome:'manual-install',checkMessage:message,
    error:message,available:null,installable:false});
  await settle();
  assert.equal(get('error').textContent,message);
  assert.equal(get('error').hidden,false);
  assert.equal(get('install').hidden,true);
});

test('rollback posts only after confirmation and same-version recovery reports the error', async () => {
  const {backend, get, tick} = panel();
  await settle();
  get('rollback').click();
  assert.match(get('confirm-text').textContent, /v0\.1\.9/);
  assert.equal(backend.posts.length, 0);
  await get('confirm').click();
  assert.equal(backend.posts[0].url, '/updates/rollback');
  assert.deepEqual(backend.posts[0].body, {});
  Object.assign(backend.status, {phase: 'rolled-back', token: 'instance-2', error: '新版本启动失败'});
  await tick();
  assert.equal(backend.reloads, 0);
  assert.equal(get('check').disabled, false);
  assert.match(get('status').textContent, /已恢复/);
  assert.equal(get('error').textContent, '新版本启动失败');
});

test('the settings checkbox and manual check use local authenticated POST requests', async () => {
  const {backend, get} = panel();
  await settle();
  backend.status.autoCheck = false;
  get('auto').checked = false;
  await get('auto').change();
  await get('check').click();
  assert.deepEqual(backend.posts.map(({url, body}) => ({url, body})), [
    {url: '/updates/settings', body: {autoCheck: false}}, {url: '/updates/check', body: {}},
  ]);
  assert.ok(backend.posts.every(({options}) =>
    options.credentials === 'omit' && options.headers['X-Update-Token'] === 'instance-1'));
  assert.equal(get('auto').checked, false);
});

test('the panel only claims the latest release after a known current outcome', async () => {
  const {backend, get, tick} = panel();
  Object.assign(backend.status, {available: null, checkOutcome: null});
  await settle();
  assert.equal(get('checked').dateTime, '2026-12-02T10:03:45Z');
  assert.match(get('status').textContent, /请重新检查/);

  backend.status.checkOutcome = 'available';
  await tick();
  assert.match(get('status').textContent, /请重新检查/);

  backend.status.checkOutcome = 'current';
  await tick();
  assert.equal(get('status').textContent, '已是最新正式版。');
});

test('rate-limit feedback gives the local retry time and unlocks only checking at expiry', async () => {
  const {backend, get, tick, delay} = panel();
  const deadline = initialTime + 2500;
  Object.assign(backend.status, {checkOutcome: 'rate-limited', retryAt: deadline / 1000, phase: 'error'});
  await settle();
  assert.equal(get('retry-label').hidden, false);
  assert.equal(get('retry').hidden, false);
  assert.equal(get('retry-time').dateTime, new Date(deadline).toISOString());
  assert.equal(get('retry-time').textContent,
    new Intl.DateTimeFormat('zh-CN', {dateStyle: 'medium', timeStyle: 'medium'}).format(deadline));
  assert.match(get('status').textContent, /GitHub 暂时限制/);
  assert.equal(get('check').disabled, true);
  assert.equal(get('auto').disabled, false);
  assert.equal(get('install').disabled, false);
  assert.equal(get('rollback').disabled, false);
  get('check').click();
  assert.equal(backend.posts.length, 0);

  assert.equal(delay(), 2500);
  await tick(2500);
  assert.equal(get('check').disabled, false);
  assert.equal(get('retry').hidden, true);
  assert.match(get('status').textContent, /上次更新检查遇到 GitHub 限流，现在可以重试/);
  await get('check').click();
  assert.equal(backend.posts[0].url, '/updates/check');
});

test('a new completed check replaces its stale submission error and reports network failure', async () => {
  const {backend, get, tick} = panel();
  Object.assign(backend.status, {available: null, checkOutcome: 'network-error', phase: 'error'});
  await settle();
  assert.match(get('status').textContent, /检查网络后重试/);
  assert.equal(get('check').disabled, false);

  backend.postStatus = 409;
  backend.postBody = {error: '已有更新检查正在进行。'};
  await get('check').click();
  assert.equal(get('error').textContent, '已有更新检查正在进行。');
  assert.equal(get('error').hidden, false);

  Object.assign(backend.status, {lastChecked: '2026-12-02T10:04:02Z', checkOutcome: 'current', phase: 'idle'});
  await tick();
  assert.equal(get('status').textContent, '已是最新正式版。');
  assert.equal(get('error').hidden, true);
});
