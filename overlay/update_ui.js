(() => {
  'use strict';

  const item = name => document.getElementById('update-' + name);
  const entry = item('entry');
  if (!entry || new URLSearchParams(window.location.search).get('demo') === '1') return;

  const dialog = item('dialog');
  const status = item('status');
  const check = item('check');
  const automatic = item('auto');
  const install = item('install');
  const rollback = item('rollback');
  const confirm = item('confirm');
  const cancel = item('cancel');
  const localTime = new Intl.DateTimeFormat('zh-CN', {dateStyle: 'medium', timeStyle: 'medium'});
  const phases = {
    checking: '正在检查正式版本…',
    downloading: '正在下载和校验更新…',
    restarting: '正在重启面板服务…',
    'rolled-back': '已恢复到可用版本。',
    error: '更新操作未完成。',
  };
  const busyPhases = new Set(['checking', 'downloading', 'restarting']);
  const failedChecks = new Set(['network-error', 'rate-limited', 'invalid-manifest']);

  let snapshot = null;
  let loadedVersion = '';
  let confirmation = null;
  let transition = null;
  let timer;
  let reading = false;
  let requesting = false;
  let reloading = false;
  let reconnecting = false;
  let error = '';
  let checkError = false;

  function text(element, value) {
    if (element.textContent !== value) element.textContent = value;
  }

  function releaseLink(value) {
    const pattern = /^https:\/\/github\.com\/Justin-Ju-0413\/AIUsageTracker-Desktop\/releases\/tag\/v\d+\.\d+\.\d+$/;
    return typeof value === 'string' && pattern.test(value) ? value : '';
  }

  function busy() {
    return requesting || Boolean(transition) || busyPhases.has(snapshot?.phase);
  }

  function retryDeadline() {
    if (!failedChecks.has(snapshot?.checkOutcome)) return 0;
    const retryAt = snapshot?.retryAt;
    if (!Number.isFinite(retryAt)) return 0;
    const timestamp = new Date(retryAt * 1000).getTime();
    return timestamp > Date.now() ? timestamp : 0;
  }

  function checkStatus(installable, retry) {
    const {available, checkOutcome, lastChecked} = snapshot;
    if (checkOutcome === 'rate-limited') {
      return retry ? 'GitHub 暂时限制了更新检查。' : '上次更新检查遇到 GitHub 限流，现在可以重试。';
    }
    if (checkOutcome === 'network-error') return snapshot.checkMessage || '上次更新检查未完成，请检查网络后重试。';
    if (checkOutcome === 'invalid-manifest') return snapshot.checkMessage || '更新清单未通过校验，已停止本次更新。';
    const suffix = snapshot.checkCached ? '（本机缓存）。' : '。';
    if (available) return (installable ? '有新版本可安装' : '此版本需要手动安装') + suffix;
    if (checkOutcome === 'current') return snapshot.checkCached ? '上次检查没有可用更新' + suffix : '已是最新正式版。';
    return lastChecked ? '请重新检查，确认是否有新版本。' : '尚未检查更新。';
  }

  function render() {
    if (!snapshot) return;
    const {available, current, previous, lastChecked, autoCheck, phase} = snapshot;
    const blocked = busy() || reconnecting;
    const actionDisabled = blocked || Boolean(confirmation) || !snapshot.token;
    const installable = Boolean(available) && snapshot.installable !== false;
    const failedCheck = failedChecks.has(snapshot.checkOutcome);
    const lastTime = Date.parse(lastChecked);
    const checked = item('checked');
    entry.hidden = false;
    entry.classList.toggle('on', Boolean(available));
    entry.setAttribute('aria-label', available ? '软件更新，有可用版本' : '软件更新');
    text(item('installed'), current || '—');
    text(item('available'), available && failedCheck ? available+'（上次成功检查）' : available || '—');
    text(checked, Number.isFinite(lastTime) ? localTime.format(lastTime) : '—');
    checked.dateTime = Number.isFinite(lastTime) ? lastChecked : '';
    const retry = retryDeadline();
    const retryTime = item('retry-time');
    item('retry-label').hidden = item('retry').hidden = !retry;
    text(retryTime, retry ? localTime.format(retry) : '');
    retryTime.dateTime = retry ? new Date(retry).toISOString() : '';
    const nextTime = item('next-time');
    const next = Number.isFinite(snapshot.nextAutoAt) ? new Date(snapshot.nextAutoAt*1000) : null;
    const showNext = failedCheck && !blocked && autoCheck && next && next.getTime() > Date.now();
    item('next-label').hidden = item('next').hidden = !showNext;
    text(nextTime, showNext ? localTime.format(next) : '');
    nextTime.dateTime = showNext ? next.toISOString() : '';
    const lastSuccessful = Date.parse(snapshot.lastSuccessfulCheck);
    const showSuccess = failedCheck && Number.isFinite(lastSuccessful);
    const successTime = item('success-time');
    item('success-label').hidden = item('success').hidden = !showSuccess;
    text(successTime, showSuccess ? localTime.format(lastSuccessful) : '');
    successTime.dateTime = showSuccess ? snapshot.lastSuccessfulCheck : '';
    const phaseMessage = phase === 'error' && failedCheck ? '' : phases[phase];
    const statusText = reconnecting ? '正在等待面板服务重新连接…' : phaseMessage || checkStatus(installable, retry);
    text(status, statusText);
    const message = error || (snapshot.error !== statusText && !(failedCheck && snapshot.error === snapshot.checkMessage)
      ? snapshot.error : '') || '';
    text(item('error'), message);
    item('error').hidden = !message;
    check.disabled = actionDisabled || Boolean(retry);
    automatic.disabled = actionDisabled;
    automatic.checked = autoCheck !== false;
    install.hidden = !installable;
    install.disabled = actionDisabled;
    rollback.hidden = !previous;
    rollback.disabled = actionDisabled;
    item('notes-box').hidden = !snapshot.notes;
    text(item('notes'), snapshot.notes || '');
    const url = releaseLink(snapshot.releaseUrl);
    const link = item('release');
    link.hidden = !url;
    if (url) link.href = url;
    else link.removeAttribute('href');
    item('confirmation').hidden = !confirmation;
    confirm.disabled = blocked || !snapshot.token;
    if (confirmation) {
      const label = confirmation.action === 'install' ? '安装' : '回退到';
      text(item('confirm-text'), `${label} ${confirmation.version} 后，面板会重新加载。`);
      text(confirm, confirmation.action === 'install' ? '确认安装' : '确认回退');
    }
  }

  function schedule() {
    window.clearTimeout(timer);
    if (snapshot && !reloading) {
      const delay = busy() || reconnecting ? 1000 : dialog.open ? 3000 : 30000;
      const retryDelay = retryDeadline() - Date.now();
      timer = window.setTimeout(refresh, retryDelay > 0 ? Math.min(delay, retryDelay) : delay);
    }
  }

  async function getStatus() {
    const response = await fetch('/updates/status', {
      cache: 'no-store', credentials: 'omit', mode: 'same-origin', signal: AbortSignal.timeout(4000),
    });
    if (!response.ok) {
      if (response.status === 404) return null;
      throw Error('update status unavailable');
    }
    return response.json();
  }

  async function refresh() {
    if (reading || requesting || reloading) return;
    window.clearTimeout(timer);
    reading = true;
    try {
      const next = await getStatus();
      if (!next?.enabled) {
        entry.hidden = true;
        snapshot = null;
        if (dialog.open) dialog.close();
        return;
      }
      if (!loadedVersion) loadedVersion = next.current;
      if (next.current && next.current !== loadedVersion && next.phase !== 'restarting') {
        reloading = true;
        window.location.reload();
        return;
      }
      reconnecting = false;
      if (transition && busyPhases.has(next.phase)) transition.active = true;
      if (transition && !busyPhases.has(next.phase) && (
        transition.active || next.token !== transition.token || ['error', 'rolled-back'].includes(next.phase)
      )) transition = null;
      if (confirmation && (busyPhases.has(next.phase) || confirmation.version !== (
        confirmation.action === 'install' ? next.available : next.previous
      ))) confirmation = null;
      if (checkError && next.checkOutcome && next.lastChecked && (
        next.lastChecked !== snapshot?.lastChecked || next.checkOutcome !== snapshot?.checkOutcome
      )) {
        error = '';
        checkError = false;
      }
      snapshot = next;
    } catch {
      reconnecting = Boolean(snapshot);
    } finally {
      if (transition && Date.now() >= transition.until) {
        transition = null;
        error = '等待更新结果超时。面板恢复连接后可再次检查。';
        checkError = false;
      }
      reading = false;
      render();
      schedule();
    }
  }

  async function command(action, payload = {}) {
    if (!snapshot?.token || busy() || reconnecting || (action === 'check' && retryDeadline())) return;
    error = '';
    checkError = false;
    if (action === 'install' || action === 'rollback') {
      transition = {token: snapshot.token, until: Date.now() + 120000, active: false};
    }
    requesting = true;
    render();
    try {
      const response = await fetch('/updates/' + action, {
        method: 'POST', cache: 'no-store', credentials: 'omit', mode: 'same-origin',
        headers: {'Content-Type': 'application/json', 'X-Update-Token': snapshot.token},
        body: JSON.stringify(payload), signal: AbortSignal.timeout(5000),
      });
      if (!response.ok) {
        transition = null;
        const result = await response.json().catch(() => null);
        error = typeof result?.error === 'string' ? result.error : '操作未能提交，请检查更新状态后重试。';
        checkError = action === 'check';
      } else if (action === 'settings') {
        snapshot.autoCheck = payload.autoCheck;
      }
    } catch {
      if (transition) reconnecting = true;
      else {
        error = '暂时无法连接面板服务，请稍后重试。';
        checkError = action === 'check';
      }
    } finally {
      requesting = false;
      render();
      await refresh();
    }
  }

  function ask(action, version) {
    if (busy() || reconnecting || !version) return;
    confirmation = {action, version};
    render();
    cancel.focus();
  }

  entry.addEventListener('click', () => {
    dialog.showModal();
    entry.setAttribute('aria-expanded', 'true');
    void refresh();
  });
  dialog.addEventListener('close', () => {
    entry.setAttribute('aria-expanded', 'false');
    confirmation = null;
    render();
    schedule();
  });
  check.addEventListener('click', () => command('check'));
  automatic.addEventListener('change', () => command('settings', {autoCheck: automatic.checked}));
  install.addEventListener('click', () => ask('install', snapshot.available));
  rollback.addEventListener('click', () => ask('rollback', snapshot.previous));
  cancel.addEventListener('click', () => {
    const button = confirmation?.action === 'install' ? install : rollback;
    confirmation = null;
    render();
    button.focus();
  });
  confirm.addEventListener('click', () => {
    if (!confirmation || busy() || reconnecting) return;
    const {action, version} = confirmation;
    confirmation = null;
    status.focus();
    return command(action, action === 'install' ? {version} : {});
  });

  void refresh();
})();
