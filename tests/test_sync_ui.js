'use strict';

const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {randomUUID} = require('node:crypto');
const http = require('node:http');
const {once} = require('node:events');
const fs = require('node:fs');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');

// Installed before the dashboard scripts so every request stays in the fixture.
function installFixture() {
  window.fixture = {
    now: Date.parse('2026-12-10T04:00:00Z'),
    recent: '2026-12-10T03:59:00Z', annual: '2026-11-01T01:02:00Z',
    collector: {state:'quiet',age_seconds:480,feed:{state:'pending',pending_bytes:2048}},
    check: {state:'lagging',delta:105,completed:{first:'2026-11-11',last:'2026-12-09',recorded:5,matched:2,
      differences:[{date:'2026-12-08',history_tokens:200,report_tokens:300},
        {date:'2026-12-07',history_tokens:0,report_tokens:null},
        {date:'2026-12-06',history_tokens:10,report_tokens:10}]}},
    status: {configured:false, signedIn:false, enabled:false, phase:'idle', devices:[], token:'fixture'},
    library:{token:'local-fixture',auto:true,backups:[{id:7,kind:'auto',created:'2026-12-09T03:00:00Z',valid:false}]},
    prefs:{token:'preferences',pinned:false,config:{history:'fixture.json',tool:'',timezone:'Asia/Shanghai',enabled:false},
      automation:{auto:true,week:true,month:true},zones:['Asia/Shanghai','UTC']},
    exports:[],
    posts: [], devicesRead: [],
  };
  const f = window.fixture;
  f.prefs.defaults={...f.prefs.config};
  Date.now = () => f.now;
  window.fetch = async (url, options = {}) => {
    const {pathname, searchParams} = new URL(url, 'http://fixture.invalid');
    const s = f.status;
    let data = {};
    if (pathname.startsWith('/settings/')) {
      if (pathname==='/settings/status') return Response.json(f.prefs);
      if (options.method!=='POST' || options.headers['X-Settings-Token']!==f.prefs.token) throw Error('settings token');
      const body=JSON.parse(options.body);
      if (pathname==='/settings/automation') return Response.json(Object.assign(f.prefs.automation,body));
      if (pathname==='/settings/detect') return Response.json({path:'ccusage.exe',choice:'verified'});
      if (pathname==='/settings/select') return Response.json({path:'new.json',choice:'picked',
        summary:{first:'2026-10-01',last:'2026-10-09',days:9,rows:42}});
      if (pathname==='/settings/apply') {
        if (body.history!=='picked' || body.tool!=='verified') throw Error('raw path sent by panel');
        f.prefs.config={history:'new.json',tool:'ccusage.exe',timezone:body.timezone,enabled:body.enabled};
        return Response.json(f.prefs);
      }
      throw Error(pathname);
    }
    if (pathname.startsWith('/library/')) {
      const library=f.library;
      if (pathname==='/library/status') return Response.json(library);
      if (options.method!=='POST' || options.headers['X-Library-Token']!==library.token) throw Error('library token');
      const body=JSON.parse(options.body);
      if (['/library/reports','/library/generate'].includes(pathname)) {
        const weekly=body.kind==='week';
        const dates=weekly?['2026-11-30','2026-11-23']:['2026-11-01'];
        if (!weekly && !f.generated && pathname==='/library/reports')
          return Response.json({enabled:true,report:null,dates:[]});
        if (!weekly) f.generated=true;
        const first=body.first || dates[0], tokens=first===dates[0]?500:100;
        return Response.json({enabled:f.prefs.automation[body.kind],dates,report:{
          first,days:weekly?7:30,recorded:5,tokens,average:tokens/5,priorDays:3,priorAverage:50,change:weekly?1:null,
          peak:{date:first,tokens:200},cacheShare:weekly?0.8:null,verifiedInput:200,cached:160,
          median:60,anomalies:[{date:first,tokens:200,high:true}],generated:f.recent,
          models:[{name:'<b>demo</b>',tokens}],sources:[{name:'codex',tokens}]
        }});
      }
      if (pathname==='/library/report-export') return Response.json({name:'fixture-'+body.first+'.md'});
      if (pathname==='/library/settings') library.auto=body.auto;
      else if (pathname==='/library/backup') library.backups.unshift({id:8,kind:'manual',valid:true,
        created:f.recent,days:2,rows:5,tokens:410,first:'2026-12-01',last:'2026-12-02'});
      else if (pathname==='/library/preview') data={id:body.id,stamp:'preview',keep:2,conflicts:1,
        add:{days:2,rows:3,tokens:310},dates:['2026-12-01','2026-12-02']};
      else if (pathname==='/library/restore') {
        if (body.id!==8 || body.stamp!=='preview') throw Error('unconfirmed restore');
        if (f.changed) return Response.json({error:'已变化，请重新预览。'},{status:409});
        library.lastRecovery=11;
        data={add:{rows:3}};
      } else if (pathname==='/library/undo' && body.id===11) library.lastRecovery=null;
      else if (pathname==='/library/export') {
        f.exports.push(body);
        data={days:1,rows:1,tokens:50,name:'fixture.'+body.format};
      } else throw Error(pathname);
      return Response.json(data);
    }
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
        const date=new Date(t).toISOString().slice(0,10), rows=[];
        const amount={'2026-12-10':100,'2026-12-09':200,'2026-12-08':0,'2026-12-02':50}[date];
        if (amount !== undefined) {
          rows.push({source_id:'codex',source_name:'Codex',model:'sample',tokens:amount,
            input:amount*0.9,output:amount*0.1});
          if (pathname === '/analytics.json') rows[0].cached_input=amount*0.8;
        }
        if (date === today) {
          rows.push({source_id:'agent',source_name:'Agent',model:'other',tokens:60,input:40,output:20});
          rows.push({source_id:'agent',source_name:'Agent',model:'extra',tokens:15,input:19,output:20});
        }
        days.push({date,has_records:!!rows.length,rows});
      }
      if (pathname === '/sync/analytics') f.devicesRead.push(searchParams.get('device'));
      if (pathname === '/sync/analytics' && start && f.pendingCalendar) {
        f.pendingCalendar = false;
        s.receivedAt = new Date(f.now).toISOString();
        return Response.json({pending:true},{status:202});
      }
      data = {today, days, window_controls:false, history_start:'2025-01-01',
        history_updated_at:start ? f.annual : f.recent};
      if (pathname === '/analytics.json' && !start) {
        if (f.broken) return Response.json({collector:{state:'missing'},library_enabled:true,settings_enabled:true},{status:503});
        Object.assign(data,{collector:f.collector,codex_check:f.check,library_enabled:true,settings_enabled:true,
          recovered_rows:f.library.lastRecovery ? 3 : 0});
      }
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
  const heat = () => el('heat-map').querySelectorAll('button');
  const part = key => el('composition-values').querySelector('[data-part="'+key+'"]')?.children[1].textContent;
  const chart = async name=>{
    document.querySelector('[data-chart="'+name+'"]').click();
    await settle();
  };
  check(el('sync-entry').hidden && el('sync-scope').hidden && !f.posts.length, 'local release exposed sync');
  await click('settings-entry');
  await click('prefs-auto-tab');
  await click('prefs-week');
  check(!f.prefs.automation.week && f.prefs.automation.month,'report toggle changed wrong type');
  await click('prefs-source-tab');
  await click('prefs-detect');
  check(!el('prefs-check').checked && el('prefs-tool-path').textContent==='ccusage.exe','detect enabled tool');
  await click('prefs-check');
  await click('prefs-pick-history');
  check(el('prefs-history-info').textContent.includes('42 条') && f.prefs.config.history==='fixture.json','selection wrote before save');
  el('prefs-zone').value='UTC';
  await click('prefs-apply');
  check(f.prefs.config.enabled && f.prefs.config.timezone==='UTC' && f.prefs.config.history==='new.json','preferences not applied');
  await click('prefs-close');
  await click('report-entry');
  check(el('report-mode').textContent.includes('已关闭') && el('report-tokens').textContent==='500 Token','weekly report');
  check(el('report-change').textContent==='+100%' && el('report-cache').textContent.includes('80%'),'report metrics');
  check(!el('report-models').querySelector('b') && el('report-anomalies').textContent.includes('偏高'),'report rendering');
  await select('report-period','2026-11-23');
  check(el('report-tokens').textContent==='100 Token','report date selection');
  await click('report-export');
  check(el('report-result').textContent.includes('2026-11-23.md'),'export wrong report');
  await click('report-month');
  check(el('report-content').hidden && !el('report-empty').hidden,'missing report showed old data');
  await click('report-refresh');
  check(!el('report-content').hidden && el('report-change').textContent==='—' &&
    el('report-cache').textContent.includes('暂无'),'monthly report fabricated a share');
  await click('report-close');
  await click('composition-toggle');
  check(part('cached')==='80' && part('fresh')==='10' && part('unknownInput')==='40' &&
    part('output')==='30' && part('unsplit')==='15', 'incorrect composition');
  await chart('heat');
  check(heat().length===90 && !el('heat-view').hidden && el('period-controls').hidden, '90 day activity');
  await select('model-filter','sample');
  check(el('heat-mean').textContent==='88' && el('heat-count').textContent.includes('4 / 90'), 'activity denominator');
  check(el('heat-change').textContent==='+100%' && el('heat-high').textContent==='200', 'period stats');
  check(el('detail-scope').textContent.includes('350 Token') && part('cached')==='280', 'filtered breakdown');
  await click('heat-peak');
  check(el('heat-day-2026-12-09').getAttribute('aria-pressed')==='true' && part('cached')==='160', 'peak detail');
  await click('heat-day-2026-12-08');
  check(el('detail-scope').textContent.includes('0 Token') && el('heat-day-2026-12-08').dataset.level==='0',
    'recorded zero day');
  await click('heat-day-2026-12-07');
  check(el('composition').hidden && el('heat-day-2026-12-07').dataset.level==='-1', 'unknown day');
  await click('day-back');
  await click('heat-365');
  check(heat().length===365 && el('heat-map').children.length===2 && el('heat-change').textContent==='—',
    'annual band or empty comparison');
  const last=el('heat-day-2026-12-10');
  last.focus();
  last.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft',bubbles:true}));
  check(document.activeElement.id==='heat-day-2026-12-03', 'heatmap keyboard left');
  document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowUp',bubbles:true}));
  check(document.activeElement.id==='heat-day-2026-12-02', 'heatmap keyboard up');
  await click('heat-day-2026-12-02');
  await refreshUsage();
  check(part('cached')==='40' && el('model-filter').value==='sample' && el('composition').open,
    'refresh discarded selected date, model, or expansion');
  el('details-list').querySelector('button.row').click();
  check(el('details-list').querySelector('[data-part="cached"]')?.textContent.includes('40'), 'model detail');
  await click('library-entry');
  check(el('library-list').firstChild.disabled,'corrupt snapshot available');
  await click('library-auto');
  check(f.library.auto===false && !el('library-auto').checked,'auto setting');
  await click('library-backup');
  check(el('library-list').children.length===2 && !el('library-list').firstChild.disabled,'manual backup');
  await click('library-export-tab');
  await select('export-scope','current');
  await click('export-csv');
  check(f.exports[0].selection.start==='2026-12-02' && f.exports[0].selection.end==='2026-12-02' &&
    f.exports[0].selection.model==='sample' && f.exports[0].format==='csv','current filter export');
  await select('export-scope','8');
  await click('export-json');
  check(f.exports[1].selection.backup===8 && !el('export-open').hidden &&
    el('library-result').textContent.includes('fixture.json'),'snapshot export');
  await click('library-backups-tab');
  el('library-list').firstChild.click();
  await settle();
  check(!f.library.lastRecovery && el('library-confirm-stats').textContent.includes('1 条'),'preview mutated data');
  f.changed=true;
  await click('library-accept');
  check(!f.library.lastRecovery && el('library-confirm').hidden &&
    el('library-error').textContent.includes('重新预览'),'stale preview');
  f.changed=false;
  el('library-list').firstChild.click();
  await settle();
  await click('library-accept');
  check(f.library.lastRecovery===11 && el('library-notice').textContent.includes('3 条'),'confirmed supplement');
  await click('library-undo');
  await click('library-cancel');
  check(f.library.lastRecovery===11,'undo ran before confirmation');
  await click('library-undo');
  await click('library-accept');
  check(!f.library.lastRecovery && el('library-notice').hidden,'undo did not refresh');
  await click('library-close');
  await chart('bar');
  check(el('heat-view').hidden && !heat().length && el('model-filter').value==='' &&
    el('detail-scope').textContent.includes('175 Token'), 'rolling range restoration');
  await click('collector-toggle');
  const diag = id=>el('collector-'+id).textContent;
  check(diag('history').includes('8 分钟') && diag('feed').includes('2,048 字节'), 'collector timestamps or bytes');
  check(diag('today').includes('105 Token') && diag('range').includes('2/5'), 'today vs closed dates');
  check(diag('rows').includes('+100') && diag('rows').includes('0—缺记录') && diag('rows').includes('模型不同'),
    'invalid discrepancy summaries');
  f.check = {state:'advancing',delta:125};
  f.collector = {state:'recent',age_seconds:20,feed:{state:'consumed'}};
  await refreshUsage();
  check(diag('today').includes('前次已追平') && diag('today').includes('125 Token') &&
    !el('codex-check').classList.contains('attention') && !diag('rows'), 'new activity mistaken for stale data');
  f.broken = true;
  await refreshUsage();
  check(!el('library-entry').hidden,'recovery not reachable with damaged history');
  check(diag('history').includes('未找到') && !diag('rows') && !el('codex-check').textContent,
    'history error retained old diagnostics');
  f.broken = false;
  f.check = {state:'unavailable',reason:'disabled'};
  f.collector = {state:'recent',age_seconds:12,feed:{state:'consumed'}};
  await refreshUsage();
  check(diag('today').includes('未启用') && diag('feed').includes('文件末尾') && el('status-usage').hidden,
    'unconfigured offline comparison or recovery');
  check(el('sync-entry').hidden && el('sync-scope').hidden && !f.posts.length, 'reload exposed sync');
  // Exercise the retained pilot UI only behind an explicitly simulated controller.
  f.status.configured=true;
  await refreshSync();
  await click('sync-entry');
  await click('sync-login');
  check(!el('sync-preview').hidden && el('sync-dates').textContent.includes('2026-12-10'), 'missing preview');
  await click('sync-enable');
  await select('sync-device','device-b');
  check(el('collector-panel').hidden && el('collector-toggle').hidden && !diag('feed'), 'local info in cloud view');
  check(f.devicesRead.includes('device-b'), 'missing device request');
  el('sync-dialog').close();
  await click('library-entry');
  await click('library-export-tab');
  check(![...el('export-scope').options].some(option=>option.value==='current'),'cloud filter offered as local');
  await click('library-close');
  await chart('heat');
  check(heat().length===365 && !part('cached') && part('unknownInput')==='355', 'cloud inferred a cache split');
  await select('source-filter','agent');
  check(el('heat-high').textContent==='75' && part('unsplit')==='15','cloud source selection');
  await select('source-filter','');
  f.status.phase = 'offline';
  await refreshSync();
  f.pendingCalendar = true;
  await click('heat-90');
  check(el('heat-view').hidden && !heat().length && el('calendar-status').textContent.includes('尚无完整缓存'),
    'offline period mixed old data or waits forever');
  f.status.phase = 'idle';
  await refreshSync();
  await settle();
  check(heat().length===90, 'offline activity did not recover');
  await chart('line');
  f.status.receivedAt = f.recent;
  await refreshSync();
  await settle();
  f.pendingCalendar = true;
  await select('period-mode','year');
  check(!f.pendingCalendar && el('calendar-status').textContent.includes('读取'), 'missing first download');
  await new Promise(resolve => setTimeout(resolve,750));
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

// On Windows a launcher may hand off to another process and exit with empty stdout.
// Wait for assertions from the isolated page instead of treating launcher exit as a pass.
async function runBrowser(browser) {
  const overlay = path.join(__dirname,'../overlay');
  const receipt = '/result/'+randomUUID();
  let html = fs.readFileSync(path.join(overlay,'dashboard.html'),'utf8');
  html = html.replace('<head>', () => '<head><script>('+installFixture+')()</script>');
  html = html.replace('</body>', () => '<script>('+exercisePanel+')().then(()=>"passed",e=>e.message)'+
    '.then(message=>navigator.sendBeacon("'+receipt+'",message))</script></body>');
  const files = new Map([['/', ['text/html; charset=utf-8',html]]]);
  for (const asset of ['usage_charts.js','update_ui.js','logo.png']) {
    files.set('/'+asset,[asset.endsWith('.png') ? 'image/png' : 'text/javascript',fs.readFileSync(path.join(overlay,asset))]);
  }
  const {promise,resolve,reject} = Promise.withResolvers();
  const server = http.createServer((req,res)=>{
    if (req.method === 'POST' && req.url === receipt && Number(req.headers['content-length']) <= 2048) {
      let value = '';
      req.setEncoding('utf8').on('data',chunk=>{value+=chunk;});
      req.on('end',()=>{res.writeHead(204).end(); resolve(value);});
    } else if (req.method === 'GET' && files.has(req.url)) {
      const [type,body] = files.get(req.url);
      res.writeHead(200,{'Content-Type':type}).end(body);
    } else res.writeHead(404).end();
  });
  const dir = fs.mkdtempSync(path.join(tmpdir(), 'sync-ui-'));
  let timer;
  try {
    server.listen(0,'127.0.0.1');
    await once(server,'listening');
    const child = spawn(browser,['--headless','--disable-gpu','--disable-background-networking','--no-first-run',
      '--user-data-dir='+path.join(dir,'profile'),'--window-size=420,700','--virtual-time-budget=5000','--dump-dom',
      'http://127.0.0.1:'+server.address().port+'/'],{windowsHide:true,stdio:'ignore',timeout:40000});
    child.on('error',reject);
    child.on('exit',code=>{if (code) reject(Error('Browser exited with code '+code));});
    timer = setTimeout(()=>reject(Error('No result from isolated sync panel')),40000);
    assert.equal(await promise, 'passed');
  } finally {
    clearTimeout(timer);
    server.close();
    server.closeAllConnections();
    await fs.promises.rm(dir,{recursive:true,force:true,maxRetries:10,retryDelay:150});
  }
}

const browsers = process.env.CHROME_PATH ? [['Custom Chromium',process.env.CHROME_PATH]] : [
  ['Edge',path.join(process.env['ProgramFiles(x86)'] || '', 'Microsoft/Edge/Application/msedge.exe')],
  ['Chrome',path.join(process.env.ProgramFiles || '', 'Google/Chrome/Application/chrome.exe')],
];
for (const [name,browser] of browsers) {
  test(name+' — preferences, local reports, backups, exports, heatmap and offline sync', async () => {
    assert.ok(fs.existsSync(browser), 'Missing '+name+'. Set CHROME_PATH to test one browser locally.');
    await runBrowser(browser);
  });
}
