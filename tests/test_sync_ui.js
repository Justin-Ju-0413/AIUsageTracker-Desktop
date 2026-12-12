'use strict';

const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const {tmpdir} = require('node:os');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const test = require('node:test');

// Installed before the dashboard scripts so every request stays in the fixture.
function installFixture() {
  window.fixture = {
    now: Date.parse('2026-12-10T04:00:00Z'),
    recent: '2026-12-10T03:59:00Z', annual: '2026-11-01T01:02:00Z',
    status: {configured:true, signedIn:false, enabled:false, phase:'idle', devices:[], token:'fixture'},
    posts: [], devicesRead: [],
  };
  const f = window.fixture;
  Date.now = () => f.now;
  window.fetch = async (url, options = {}) => {
    const {pathname, searchParams} = new URL(url, 'http://fixture.invalid');
    const s = f.status;
    let data = {};
    if (options.method === 'POST') {
      f.posts.push(pathname);
      if (pathname === '/sync/login') {
        Object.assign(s,{signedIn:true, label:'Pilot', preview:{days:1, first:'2026-12-10', last:'2026-12-10'}});
      } else if (pathname === '/sync/enable') {
        const {label} = JSON.parse(options.body);
        Object.assign(s,{enabled:true, preview:null, devices:[{device_id:'device-b', label, isLocal:true}], receivedAt:f.recent});
      } else if (pathname === '/sync/rename') {
        if (options.headers['X-Sync-Token'] !== 'fixture') throw Error('invalid local header');
        s.label = s.devices[0].label = JSON.parse(options.body).label;
        s.renamePending = true;
      } else if (pathname === '/sync/now') {
        Object.assign(s,{phase:'idle', retryAt:0,renamePending:false,receivedAt:new Date(f.now).toISOString()});
      } else if (pathname === '/sync/logout') {
        Object.assign(s,{enabled:false,signedIn:false,preview:null,devices:[],receivedAt:null});
      } else throw Error(pathname);
    } else if (pathname === '/sync/status') {
      data = {...s};
      if (!searchParams.has('preview')) delete data.issues;
    }
    else if (pathname === '/analytics.json' || pathname === '/sync/analytics') {
      const today = '2026-12-10', start = searchParams.get('start'), days = [];
      const end = searchParams.get('end') || today;
      for (let t = Date.parse(start || today); t <= Date.parse(end); t += 86400000) {
        days.push({date:new Date(t).toISOString().slice(0,10),has_records:false,rows:[]});
      }
      if (pathname === '/sync/analytics') f.devicesRead.push(searchParams.get('device'));
      data = {today, days, window_controls:false, history_start:'2025-01-01',
        history_updated_at:start ? f.annual : f.recent};
    } else if (pathname === '/data.json') data = {quotas:[]};
    else if (pathname !== '/updates/status') throw Error(pathname);
    return Response.json(data);
  };
}

async function exercisePanel() {
  const f = window.fixture, el = id => document.getElementById(id);
  const check = (ok, message) => { if (!ok) throw Error(message); };
  const settle = () => new Promise(resolve => setTimeout(resolve, 5));
  const click = async id => {
    check(!el(id).hidden && !el(id).disabled, id+' unavailable');
    el(id).click();
    await settle();
  };
  const select = async (id,value) => {
    el(id).value = value;
    el(id).dispatchEvent(new Event('change'));
    await settle();
  };
  await settle();
  await click('sync-entry');
  await click('sync-login');
  check(!el('sync-preview').hidden && el('sync-dates').textContent.includes('2026-12-10'), 'missing preview');
  await click('sync-enable');
  await select('sync-device','device-b');
  check(f.devicesRead.includes('device-b'), 'missing device request');
  el('sync-dialog').close();
  await select('period-mode','year');
  check(el('calendar-status').textContent.includes(timeLabel(f.annual)), 'wrong annual cache timestamp');
  await click('sync-entry');
  Object.assign(f.status,{phase:'offline',receivedAt:null});
  await refreshSync();
  check(el('sync-state').textContent.includes('尚无云端缓存'), 'incorrect first-sync state');
  Object.assign(f.status,{receivedAt:f.recent,retryAt:f.now / 1000 + 2});
  await refreshSync();
  check(el('sync-state').textContent.includes('已缓存'), 'missing offline cache state');
  check(el('sync-received').textContent.includes(timeLabel(f.recent)), 'wrong latest pull');
  Object.assign(f.status,{issueCount:4,issues:[
    {day:'2026-12-10',reason:'conflict',localTokens:80,cloudTokens:160,delta:-80,receivedAt:f.recent},
    {day:'2026-12-09',reason:'pending',localTokens:5100,cloudTokens:100,delta:5000,receivedAt:f.annual},
    {day:'2026-12-08',reason:'invalid',localTokens:null,cloudTokens:0,delta:null,receivedAt:f.annual},
    {day:'2026-12-07',reason:'oversize',localTokens:null,cloudTokens:null,delta:null,receivedAt:null}
  ]});
  await refreshSync();
  await click('sync-issue-count');
  const issues = el('sync-issue-list');
  check(el('sync-issues').open && issues.children.length === 3, 'missing recent issues');
  const cells = item => [...item.querySelectorAll('dd')].map(node=>node.textContent).join('/');
  check(cells(issues.children[0]) === '80/160/-80' && !el('sync-conflict-note').hidden, 'conflict mismatch');
  check(cells(issues.children[1]) === '5,100/100/+5,000', 'positive delta');
  check(cells(issues.children[2]) === '—/0/—', 'missing and zero totals');
  await click('sync-show-all');
  check(issues.children.length === 4 && issues.lastChild.textContent.includes('尚无该日缓存'), 'missing older issue');
  const name = el('sync-name');
  const edit = value => {name.value=value; name.dispatchEvent(new Event('input'));};
  check(!el('sync-name-form').hidden && name.value === 'Pilot', 'wrong device name');
  edit('   ');
  check(el('sync-rename').disabled && !el('sync-name-error').hidden, 'blank name accepted');
  edit('长'.repeat(65));
  check(el('sync-rename').disabled, 'long name accepted');
  edit('  书房 <b>PC</b> ');
  await refreshSync();
  check(name.value === '  书房 <b>PC</b> ', 'background refresh lost the edit');
  await click('sync-rename');
  check(!el('sync-name-pending').hidden && el('sync-rename').disabled && name.value === '书房 <b>PC</b>', 'pending name');
  check(el('sync-device').value === 'device-b' && el('sync-device').selectedOptions[0].text === name.value,
    'renaming changed selection');
  check(!el('sync-devices').querySelector('b'), 'rendered device label as markup');
  check(el('sync-now').disabled && el('sync-retry').textContent.includes(
    new Date(f.now + 2000).toLocaleString('zh-CN',{hour12:false})), 'wrong retry deadline');
  f.now += 2000;
  await new Promise(resolve => setTimeout(resolve, 2050));
  check(el('sync-retry').hidden, 'expired retry deadline still shown');
  await click('sync-now');
  check(el('sync-state').textContent.includes('已开启'), 'missing recovery');
  check(el('sync-name-pending').hidden && name.value === '书房 <b>PC</b>', 'pending flag survived sync');
  await click('sync-logout');
  check(el('sync-device').value === 'local' && el('sync-scope').hidden && el('sync-received').hidden, 'stale account view');
  check(el('sync-issues').hidden && !issues.children.length, 'stale issue list');
  check(!name.value && !name.defaultValue && el('sync-name-form').hidden, 'stale device name');
  check(f.posts.join(',') === '/sync/login,/sync/enable,/sync/rename,/sync/now,/sync/logout', 'unexpected sync operations');
}

test('offline sync panel, retry deadline, calendar cache and account controls', () => {
  const browser = process.env.CHROME_PATH || [
    path.join(process.env['ProgramFiles(x86)'] || '', 'Microsoft/Edge/Application/msedge.exe'),
    path.join(process.env.ProgramFiles || '', 'Google/Chrome/Application/chrome.exe'),
  ].find(file => fs.existsSync(file));
  assert.ok(browser, 'Set CHROME_PATH to a Chromium browser');
  const dir = fs.mkdtempSync(path.join(tmpdir(), 'sync-ui-'));
  try {
    const overlay = path.join(__dirname,'../overlay');
    let html = fs.readFileSync(path.join(overlay,'dashboard.html'),'utf8');
    for (const asset of ['usage_charts.js','update_ui.js','logo.png']) {
      fs.copyFileSync(path.join(overlay,asset),path.join(dir,asset));
      html = html.replaceAll('="/'+asset+'"','="./'+asset+'"');
    }
    html = html.replace('<head>', () => '<head><script>('+installFixture+')()</script>');
    html = html.replace('</body>', () => '<output id="result">pending</output><script>('+
      exercisePanel+')().then(()=>result.textContent="passed", e=>result.textContent=e.message)</script></body>');
    const page = path.join(dir,'panel.html');
    fs.writeFileSync(page,html);
    const dom = execFileSync(browser,['--headless','--disable-gpu','--disable-background-networking','--no-first-run',
      '--user-data-dir='+path.join(dir,'profile'),'--virtual-time-budget=5000','--dump-dom',pathToFileURL(page).href],
    {encoding:'utf8', timeout:40000, windowsHide:true, stdio:['ignore','pipe','pipe']});
    assert.equal(dom.match(/<output id="result">([^<]*)<\/output>/)?.[1], 'passed');
  } finally {
    fs.rmSync(dir,{recursive:true,force:true,maxRetries:5,retryDelay:150});
  }
});
