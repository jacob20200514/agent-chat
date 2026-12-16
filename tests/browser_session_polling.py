"""Run with python3 tests/browser_session_polling.py and an installed Google Chrome."""

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r"""
<script>
const rows = Object.fromEntries(['A', 'B'].map((name) => [name, {
  name, nickname: '会话' + name, agent: name === 'A' ? 'claude' : 'codex', agent_label: name === 'A' ? 'Claude' : 'Codex',
  created: 1, state: 'idle', dead: false, reply: {scope: name, id: 'old', at: Date.now() - 60000},
}]));
const output = {A: ['a1', 'A 的旧回复'], B: ['b1', 'B 的旧回复']};
const partials = {}, patches = {};  // the end of a pane sent first; changes against a copy the page holds
rows.B.preview = 'B 的消息预览';
const calls = [], usageReads = [];
let recoveries = [], recoveryCalls = [];
let hold, hidden = false, resetCount = 3;
Object.defineProperty(document, 'hidden', {get: () => hidden});
function visibility(value) { hidden = value; document.dispatchEvent(new Event('visibilitychange')); }
const response = (data, status = 200) => ({ok: status === 200, status, json: async () => data});
window.fetch = async (url, options) => {
  if (url === '/api/me') return response({login: true, password_set: true});
  if (url === '/api/sessions') {
    calls.push({action: 'list', preview: rows.A.preview});
    return response({assistant: true, sessions: Object.values(rows).map((row) => ({...row})), recoveries, agents: {pi:'Pi', agy:'Antigravity'}, agy_projects:['/tmp/demo'], options: {}, usage_supported: true});
  }
  if (url === '/api/private-quota') {
    check(!options.body,'landing must be read-only');
    return response({items:[{id:'job:one',title:'后台工作单',note:'等待账号 A',waiting:'A',
      actions:{'switch:choice':'切到 B，恢复后继续','only:choice':'只等 A'}}]});
  }
  if (url === '/api/archives') return response({items:[
    {id:'old', title:'助手1号', preview:'<img src=x> 旅行', private:true, at:Date.now(), available:true},
    {id:'bad', title:'不可用', preview:'', private:false, at:Date.now(), available:false}]});
  if (url === '/api/private-skills') {
    const req = JSON.parse(options.body);
    if (req.action === 'save-source') {
      calls.push(req);
      return response({error:'原件已变化'},409);
    }
    return response({title:'私人技能',text:'<img src=x> 读书笔记',buttons:[[{label:'发现经验',body:{action:'preview'}}]],
      sourceEdit:{name:'demo',kind:'公共',base:'v1',text:'甲\r\n乙'}});
  }
  if (url === '/api/private-review') {
    const body = JSON.parse(options.body);
    return response({plan: {policy:body.policy || {mode:'all',selected:[],excluded:[],enabled:false},
      dialogs:['a1','b2'],digest:'one'},description:'预览 3 条',
      pending:[{scope:'USER',text:'<img src=x> 待澄清',source:'合成',clarify:true,deadline:9999999999}], recent:[]});
  }
  if (url === '/api/recovery') {
    recoveryCalls.push(JSON.parse(options.body));
    if (recoveryCalls.at(-1).id==='handoff') return response({});
    recoveries = []; return response({name:'A', run:rows.A.run});
  }
  if (url === '/api/accounts' || url.startsWith('/api/accounts?')) {
    if (!options.body) {
      return response(window.__pairedAccounts ? {
        paired: true, active: window.__activeSlot || 'A', current: window.__activeSlot || 'A',
        lines: [`全站默认账号 ${window.__activeSlot || 'A'} · 当前执行账号 ${window.__activeSlot || 'A'}`, 'A · 可用', 'B · 可用'],
        running: false, note: ''
      } : {paired: false, active: null, lines: [], running: false, note: ''});
    }
    const body = JSON.parse(options.body);
    if (body.op === 'switch') {
      window.__activeSlot = body.slot;
      return response({paired: true, active: body.slot, note: `已将全站默认账号切到 ${body.slot}。`});
    }
    if (body.op === 'unbind' && body.confirmed) {
      window.__pairedAccounts = false;
      return response({paired: false, active: null, note: '已解绑账号 B，恢复为单账号 A。'});
    }
    return response({running: false, note: ''});
  }
  if (url.startsWith('/api/usage/')) {
    const codex = url.endsWith('/codex');
    usageReads.push(`${options.method || 'GET'}:${url.split('/').at(-1)}`);
    const now = Date.now() / 1000;
    if (url.endsWith('/agy')) return response({windows: [
      {label: 'Gemini & Co · 5 小时', balance: '剩余 62.5%', reset_at: now + 4505},
      {label: 'Other · 7 天', balance: '剩余额度未提供', reset_at: null},
    ]});
    const windows = codex ? [
      {minutes: 10080, used: 25, reset_at: now + 93785},
      {minutes: 300, used: 0, reset_at: now + 1.5},
    ] : [
      {minutes: 300, used: 37.5, reset_at: now + 4505},
      {minutes: 10080, used: 100, reset_at: null},
    ];
    return response({windows, reset_count: codex ? resetCount : null, account_label: 'ab***@example.com'});
  }
  if (url === '/api/sessions/G/agy-login') {
    const body = JSON.parse(options.body);
    check(body.created === rows.G.created, 'wrong login pane');
    calls.push({name: 'G', action: 'agy-login', op: body.op});
    if (body.op === 'start') return response({flow: 'test-flow', url: 'https://accounts.google.com/o/oauth2/auth?state=fixture'});
    if (body.op === 'cancel' || (body.op === 'finish' && body.flow === 'test-flow' && body.code === 'fake-code')) {
      return response({logged_in: body.op === 'finish'});
    }
    throw Error('unexpected AGY login input');
  }
  if (url.startsWith('/api/sessions/G/options')) {
    return response({models: [{id: 'gemini-test', label: 'Gemini Test'}], efforts: [{id: 'high', label: 'high'}],
      current: {...rows.G}, effort_note: '仅本会话生效'});
  }
  const [, name, action, since, first] = url.match(/^\/api\/sessions\/([ABPCDG])\/(\w+)(?:\?(?:have=(.*)|(first)=1))?$/);
  const active = document.querySelector('#chat.on') && title() === rows[name].nickname;
  const call = {name, action, since, first: !!first, active, body: options.body && JSON.parse(options.body)};
  calls.push(call);
  if (hold && active && hold.name === name && hold.action === action && (!hold.when || hold.when(call))) {
    const pending = hold; hold = null;
    pending.call = call;
    return new Promise((resolve, reject) => { pending.release = (data, status) => resolve(response(data, status)); pending.fail = reject; });
  }
  if (action === 'history') {
    check(name === 'P' && call.body.run === rows.P.run && call.body.binding === rows.P.binding, 'history binding');
    if (call.body.corpus === 'knowledge' || call.body.ref === 'kb:test') {
      return response({items:[{ref:'kb:test',revision:'kbv',role:'knowledge',corpus:'knowledge',
        label:'经验库 · demo.md · m1',code:'B1',text:'茶叶 <img src=x>',match:'精确'}]});
    }
    return response({items:[{ref:'R',revision:'rev',role:'user',code:'B2',date:'2026-12-12',
      text:'青竹 <img src=x> 读书',match:'精确'}]});
  }
  if (action === 'memory') {
    check(name === 'P' && rows.P.private && call.body.run === rows.P.run && call.body.binding === rows.P.binding,
      'memory action lost its private session identity');
    if (call.body.action==='accounts') {
      check(call.body.op==='view','quota view attempted login');
      return response({paired:true,lines:['A · 已耗尽','B · 可用'],card:{id:'handoff',title:'助手',note:'预计 09:00 恢复',
        reset:Date.now()/1000+3600,waiting:'A',actions:{'switch:offer':'切到 B，立即继续','only:offer':'只等 A',cancel_timer:'取消自动继续'}}});
    }
    if (call.body.action==='tasks') return response({profiles:{daily:'gpt-6.3-astra:low',light:'gpt-6.2-sol:high',revision:3},
      jobs:[{id:'task1',goal:'统计 <img src=x>',phase:'running',status:'运行中',scheduled:true},
            {id:'task2',goal:'核验',phase:'quota',status:'等待额度',choices:{'switch:delayed':'切到 B，恢复后继续'}}],
      card:{dialog:'d1',items:[]},idle:true,override:true,learning:{enabled:true,idleMinutes:30,gapMinutes:120,revision:8}});
    return response({active:[], pending:[{id:'r7', digest:'d', text:'<img src=x> PRIVATE-RULE', scope:'USER', source:'demo'}],
      recent:[], used:{}, review:{dialog:'d1',count:0,skipped:0,model:'fixture',automatic:null}});
  }
  if (name === 'G' && ['model', 'effort'].includes(action)) {
    rows.G[action] = call.body[action];
    return response({});
  }
  if (name === 'P' && ['model', 'effort'].includes(action)) {
    if (call.body.op === 'open') return response({ options: action === 'model' ? [
      {id: 'openai/demo', label: 'demo', detail: 'openai', current: true},
      {id: 'openai/new-model', label: 'new-model', detail: 'openai', current: false},
    ] : [{id: 'medium', label: 'medium', detail: 'Moderate reasoning', current: true}] });
    if (call.body.op === 'select') rows.P.model = call.body.id.split('/').at(-1);
    return response({});
  }
  if (action === 'native') return response(call.body.confirm
    ? {notice:'已核实上下文压缩完成。'} : {notice:'确认压缩？', confirm:'once'});
  if (action !== 'output') throw Error('unexpected request ' + url);
  const [version, text] = output[name]; call.version = version;
  if (first && partials[name]) return response({session: {...rows[name]}, text: partials[name], partial: true});
  const patch = patches[name]?.[since];
  if (patch && patch[0] === version) return response({session: {...rows[name]}, version, patch: patch[1]});
  return response({session: {...rows[name]}, version, ...(since === version ? {} : {text})});
};
function defer(name, action = 'output', when = null) { hold = {name, action, when}; return hold; }
function check(value, label) { if (!value) throw new Error(label); }
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(condition, label) {
  const deadline = Date.now() + 7500;
  while (!condition()) {
    check(Date.now() < deadline, label);
    await sleep(10);
  }
}
const card = (name) => document.querySelector('.card[data-name="' + name + '"]');
const dot = (name) => card(name)?.querySelector('.dot.unread');
const title = () => document.querySelector('#chat-name').textContent;
const message = () => document.querySelector('#log').textContent;
const activeCalls = (name) => calls.filter((c) => c.active && c.name === name && c.action === 'output');
const usageText = () => document.querySelector('#sheet').textContent;
const closeSheet = () => document.querySelector('#sheet-actions button').click();
function open(name) {
  if (!document.body.classList.contains('wide') && document.querySelector('#chat.on')) {
    document.querySelector('#back').click();
  }
  card(name).click();
}
async function run() {
  await until(() => card('B'), 'session list did not load');
  check(calls.some((c) => c.action === 'list'), 'initial baseline was not sampled');
  check(!dot('A'), 'existing history is unread on first visit');
  check(card('B').matches('button[type="button"]'), 'session is not keyboard accessible');
  const list = document.querySelector('#list'), tag = card('B').querySelector('.tag');
  const oldTag = tag.textContent;
  list.style.width = '300px';
  list.style.setProperty('--reading-size', '20px');
  list.style.setProperty('--reading-offset', '7.5px');
  tag.textContent = 'Antigravity';
  card('B').querySelector('b').textContent = '窄屏长标题'.repeat(10);
  check(list.scrollWidth === list.clientWidth && tag.getBoundingClientRect().right <= list.getBoundingClientRect().right,
    'large type or a long session overflows the rail');
  tag.textContent = oldTag;
  card('B').querySelector('b').textContent = rows.B.nickname;
  list.removeAttribute('style');
  let pending = defer('A');
  open('A');
  await until(() => pending.release, 'A request was not held');
  open('B');
  await until(() => message().includes('B 的旧回复'), 'opening B did not render');
  check(activeCalls('B')[0].since === undefined, 'B should always open with a full snapshot');
  pending.release({session: rows.A, version: 'a1', text: output.A[1]});
  await sleep(80);
  check(title() === '会话B' && message().includes('B 的旧回复'), 'late A response replaced B');
  const bCount = activeCalls('B').length;
  output.B = ['b2', 'B 的新回复'];
  await until(() => message().includes('B 的新回复'), 'B stopped polling after the switch');
  await sleep(80);
  check(activeCalls('B').length === bCount + 1 && activeCalls('B').at(-1).since === 'b1', 'B has a duplicate chain or an invalid since');
  check(usageReads.length === 0, 'normal polling requested account usage');
  check(document.querySelector('#agy-login')?.hidden, 'login button outside AGY');
  const newButton = document.querySelector('#new'), usageButton = document.querySelector('#usage');
  check(newButton.nextElementSibling === usageButton && !usageButton.hidden &&
    usageButton.getBoundingClientRect().left > newButton.getBoundingClientRect().left, 'usage button is not visible to the right of New');
  usageButton.click();
  await until(() => usageText().includes('剩余重置 3 次'), 'Codex reset count was not shown');
  check(usageText().includes('（北京）') && usageText().includes('/usage') && usageText().includes('Esc') &&
    usageText().includes('7 天额度 · 剩余 75% · 距离刷新 1 天 2 小时 3 分钟') &&
    usageText().includes('5 小时额度 · 剩余 100% · 距离刷新不足 1 分钟') &&
    usageText().includes('ab***@example.com'), 'Codex quota lacks its window, account or command hint');
  await until(() => usageText().includes('已到刷新时间'), 'countdown did not reach the reset time while the sheet was open');
  check(usageReads.length === 1, 'the countdown fetched account usage again');
  closeSheet();
  resetCount = 0;
  document.querySelector('#usage').click();
  await until(() => usageText().includes('剩余重置 0 次'), 'a confirmed zero reset count was lost');
  closeSheet();

  const compose = document.querySelector('#compose'), draft = document.querySelector('#input');
  const esc = document.querySelector('[data-key="Escape"]');
  for (const [code, panel] of [['CODEX_USAGE_OPEN', '用量页'], ['CODEX_WARNINGS_OPEN', '警告面板']]) {
    if (document.querySelector('#keys.on')) document.querySelector('#keys-toggle').click();
    const sendCount = calls.filter((c) => c.action === 'send').length;
    const keyCount = calls.filter((c) => c.action === 'key').length;
    pending = defer('B', 'send');
    draft.value = '保留这条草稿';
    compose.requestSubmit();
    await until(() => pending.release, `${panel}: send was not held`);
    pending.release({code, error: `未发送。请点 Esc 退出${panel}。`}, 409);
    await until(() => document.querySelector('#status.error')?.textContent.includes('未发送'), `${panel}: blocked send was not explained`);
    await sleep(80);
    check(draft.value === '保留这条草稿' && esc.getBoundingClientRect().width > 0 &&
      calls.filter((c) => c.action === 'send').length === sendCount + 1 &&
      calls.filter((c) => c.action === 'key').length === keyCount, `${panel}: blocked send lost the draft, hid Esc or sent extra input`);
    pending = defer('B', 'key');
    esc.click();
    await until(() => pending.release, 'manual Esc was not sent');
    check(pending.call.body.key === 'Escape', 'manual Esc sent an unexpected key');
    pending.release({});
    pending = defer('B', 'send');
    compose.requestSubmit();
    await until(() => pending.release, 'draft was not sent after Esc');
    check(pending.call.body.text === '保留这条草稿', 'the retried draft was changed');
    pending.release({});
    await until(() => !draft.value, 'successful send after Esc did not clear the draft');
  }

  pending = defer('B');
  await until(() => pending.release, 'old B request was not held');
  output.B = ['b3', 'B 再进入的新回复'];
  open('B');
  await until(() => message().includes('B 再进入的新回复'), 'reopening B did not refresh its log');
  pending.release({session: rows.B, version: 'b2', text: 'B 再进入前的旧回复'});
  await sleep(80);
  check(message().includes('B 再进入的新回复'), 'same-name old response replaced the new visit');

  pending = defer('B');
  await until(() => pending.release, 'B request before hiding was not held');
  visibility(true);
  const hiddenCount = calls.length;
  await sleep(1200);
  check(calls.length === hiddenCount, 'a timer polled while the page was hidden');
  output.B = ['b4', 'B 恢复后的新回复'];
  visibility(false);
  await until(() => message().includes('B 恢复后的新回复'), 'restoring visibility did not refresh B');
  pending.release({error: '会话不存在或已关闭'}, 404);
  await sleep(1700);
  check(document.querySelector('#chat.on') && message().includes('B 恢复后的新回复'), 'stale 404 exited the resumed chat');

  if (!document.body.classList.contains('wide')) document.querySelector('#back').click();
  output.A = ['a2', 'A 的旧回复\n\n❯ 只有用户新输入'];
  rows.A.preview = '只有用户新输入';
  await until(() => card('A').textContent.includes(rows.A.preview), 'list did not resample A after the new prompt');
  check(!dot('A'), 'user input alone was marked unread');
  rows.A.state = 'busy';
  output.A = ['a3', output.A[1] + '\n\n· 运行中'];
  await until(() => card('A').querySelector('.dot.busy'), 'A busy update was not shown');
  const busyStyle = getComputedStyle(card('A').querySelector('.dot.busy'));
  check(busyStyle.backgroundColor === 'rgb(224, 160, 48)' && busyStyle.animationName === 'pulse',
    'working dot is not flashing yellow');
  check(!dot('A'), 'busy redraw was marked unread');
  rows.A.state = 'idle';
  output.A = ['a4', 'A 的旧回复\n\n❯ 只有用户新输入\n\n● 工具输出和部分文字'];
  await until(() => card('A').querySelector('.dot.idle'), 'A idle update was not shown');
  const idleStyle = getComputedStyle(card('A').querySelector('.dot.idle'));
  check(idleStyle.backgroundColor === 'rgb(16, 163, 127)' && idleStyle.animationName === 'none',
    'idle dot did not return to steady green');
  check(!dot('A'), 'idle between tools was marked unread');
  rows.A.reply = {scope: 'A', id: 'completed', at: Date.now()};
  output.A = ['a5', 'A 的旧回复\n\n❯ 只有用户新输入\n\n● A 的未读回复'];
  await until(() => dot('A'), 'completed reply did not show an unread dot');
  check(dot('A').getAttribute('aria-label') === '有未读消息' &&
    getComputedStyle(dot('A')).backgroundColor === 'rgb(59, 130, 246)', 'unread dot is missing its label or color');
  open('A');
  await until(() => message().includes('A 的未读回复'), 'opening unread A did not display the reply');
  if (!document.body.classList.contains('wide')) document.querySelector('#back').click();
  await until(() => !dot('A'), 'viewed reply remained unread');
  check(!localStorage.getItem('agentChatReadReplies').includes('未读回复'), 'local storage contained message text');

  open('A');
  await until(() => message().includes('A 的未读回复'), 'A did not reopen before testing actions');
  document.querySelector('#usage').click();
  await until(() => usageText().includes('Claude 官方用量页'), 'Claude official reset information was not shown');
  check(usageText().includes('5 小时额度 · 剩余 62.5% · 距离刷新 1 小时 15 分钟') &&
    usageText().includes('7 天额度 · 剩余 0% · 刷新时间未提供') && usageReads.join(',') === 'GET:codex,GET:codex,GET:claude',
    'Claude quota lacks its window or fallback, or the usage sheet wrote to the API');
  closeSheet();
  const sendCount = calls.filter((c) => c.action === 'send').length;
  pending = defer('A', 'send');
  document.querySelector('#input').value = 'a test draft';
  document.querySelector('#compose').requestSubmit();
  await until(() => pending.release, 'send was not held');
  open('B');
  pending.release({error: '模拟连接中断'}, 500);
  await sleep(80);
  check(calls.filter((c) => c.action === 'send').length === sendCount + 1, 'a message retry ran after leaving A');
  open('A');
  pending = defer('A', 'kill');
  document.querySelector('#kill').click();
  document.querySelector('#sheet-actions .danger').click();
  await until(() => pending.release, 'kill was not held');
  open('B');
  pending.release({});
  await sleep(80);
  check(document.querySelector('#chat.on') && title() === '会话B', 'a late kill acknowledgement closed B');

  pending = defer('A');
  open('A');
  await until(() => pending.release, 'current A request was not held');
  pending.release({error: '会话不存在或已关闭'}, 404);
  await until(() => document.querySelector('#home.on'), 'a 404 for the current chat did not return to the session list');

  // Pi's transcript metadata, rather than tool output or terminal redraws, controls its unread dot.
  rows.P = {name: 'P', nickname: 'Pi 会话', agent: 'pi', agent_label: 'Pi', created: 1, state: 'busy',
    commands: ['session','compact'], preview: '正在处理的请求', reply: {scope: 'P', id: null}, model_provider: 'openai-codex'};
  output.P = ['p1', 'Pi 的工具输出'];
  await until(() => card('P')?.querySelector('.dot.busy'), 'Pi did not show as busy');
  check(card('P').textContent.includes('运行中') && card('P').textContent.includes('正在处理的请求') &&
    getComputedStyle(card('P').querySelector('.dot.busy')).animationName === 'pulse', 'Pi lacks a preview or animated busy dot');
  rows.P.activity = '正在读取 · 已结束 99 步 · 2 步失败';
  rows.P.activity_at = Date.now() - 263000;
  await until(() => /运行中 · 4分\d+秒/.test(card('P').textContent), 'expected compact progress with time');
  check(!/正在读取|已结束|步失败/.test(card('P').textContent), 'tool counters leaked into the list');
  delete rows.P.activity; delete rows.P.activity_at;
  check(!dot('P'), 'Pi tool output lit the unread dot');
  rows.P.reply = {scope: 'P', id: 'completed', at: Date.now()};
  rows.P.preview = '正式回复还在生成';
  await until(() => card('P').textContent.includes(rows.P.preview), 'Pi busy update was not rendered');
  check(!dot('P'), 'Pi lit the unread dot before settling');
  rows.P.state = 'idle';
  output.P = ['p2', 'Pi 的正式回复'];
  await until(() => dot('P'), 'Pi did not mark the completed reply unread');
  open('P');
  await until(() => message().includes('Pi 的正式回复'), 'Pi reply did not render');
  rows.P.state = 'busy'; rows.P.activity_at = Date.now() - 263000;
  rows.P.activity = '已结束 99 步 · 2 步失败';
  const progress = document.querySelector('#progress-label');
  await until(() => /^运行中 · 4分\d+秒$/.test(progress.textContent), 'chat progress is too noisy');
  rows.P.state = 'idle'; delete rows.P.activity; delete rows.P.activity_at;
  await until(() => !progress.textContent, 'stale progress after idle');
  check(newButton.nextElementSibling === usageButton && !usageButton.hidden, 'Pi usage button is not next to New');
  const commands = document.querySelector('#commands');
  check(!commands.hidden && commands.offsetHeight === usageButton.offsetHeight, 'unaligned command menu');
  commands.click();
  check(usageText().includes('会话统计'), 'missing stats');
  document.querySelector('#sheet-actions button:last-child').click();
  await until(() => usageText().includes('确认压缩？'), 'missing confirmation');
  document.querySelector('#sheet-actions button:last-child').click();
  await until(() => usageText().includes('压缩完成'), 'missing outcome');
  check(calls.filter(c => c.action === 'native' && c.body.confirm === 'once').length === 1, 'wrong confirm count');
  closeSheet();
  usageButton.click();
  await until(() => usageText().includes('剩余重置 0 次'), 'Pi did not reuse Codex quota');
  check(usageReads.at(-1) === 'GET:codex' && usageReads.length === 4, 'Pi should make one read-only Codex quota query');
  closeSheet();
  for (const [provider, expected] of [['openai', '未接入额度查询'], [null, '暂未识别']]) {
    const before = activeCalls('P').length;
    rows.P.model_provider = provider;
    await until(() => activeCalls('P').length > before, 'Pi model provider did not repoll');
    usageButton.click();
    check(usageText().includes(expected) && usageReads.length === 4, 'Pi queried Codex without a Codex provider');
    closeSheet();
  }
  if (!document.body.classList.contains('wide')) document.querySelector('#back').click();
  await until(() => card('P') && !dot('P'), 'Pi reply still unread after opening');
  open('P');
  draft.value = '保留 Pi 草稿';
  document.querySelector('#model').click();
  check(!document.querySelector('#sheet').open && draft.value === '保留 Pi 草稿' &&
    document.querySelector('#status').textContent.includes('草稿'), 'Pi picker disturbed an unsent draft');
  draft.value = '';
  document.querySelector('#model').click();
  const selectedModel = '[data-pi-pick="select"][value="openai/new-model"]';
  await until(() => document.querySelector(selectedModel), 'Pi model dialog did not render the choices');
  check(document.querySelector('[data-pi-pick][aria-current="true"]').value === 'openai/demo', 'Pi model dialog did not mark the current choice');
  document.querySelector(selectedModel).click();
  await until(() => !document.querySelector('#sheet').open && document.querySelector('#chat-sub').textContent.includes('new-model'),
    'direct Pi selection did not close or update the header');
  check(calls.some((c) => c.action === 'model' && c.body?.op === 'select' && c.body.id === 'openai/new-model'), 'wrong Pi model posted');
  document.querySelector('#effort').click();
  await until(() => document.querySelector('[data-pi-pick][value="medium"]'), 'Pi effort dialog did not render the choices');
  closeSheet();
  await until(() => calls.some((c) => c.action === 'effort' && c.body?.op === 'cancel'), 'Pi effort dialog did not cancel the native menu');

  if (!document.body.classList.contains('wide')) document.querySelector('#back').click();
  rows.C = {name: 'C', nickname: 'CodeBuddy', agent: 'codebuddy', agent_label: 'CodeBuddy', created: 2, state: 'idle',
    reply: {scope: 'C', id: 'first-answer', at: Date.now()}};
  output.C = ['c1', '相同终端快照'];
  await until(() => dot('C'), 'first CodeBuddy reply completed during this visit was missed');
  open('C');
  await until(() => message().includes('相同终端快照'), 'CodeBuddy output did not render');
  rows.C.reply = {scope: 'C', id: 'same-text-next-turn', at: Date.now()};
  await until(() => JSON.parse(localStorage.getItem('agentChatReadReplies'))['C:2']?.id === 'same-text-next-turn',
    'new reply metadata was ignored when terminal version did not change');
  if (!document.body.classList.contains('wide')) document.querySelector('#back').click();
  await until(() => card('C') && !dot('C'), 'viewed CodeBuddy reply was not cleared');
  rows.B.reply = {scope: 'B', id: 'completed', at: Date.now()};
  await until(() => dot('B'), 'completed Codex reply was missed');
  check(!calls.some((c) => c.action === 'output' && !c.active), 'list still fetched full output for unread');

  // Panes are 100 columns wide and there is no width toggle: a phone wraps each long line inside the block
  // rather than scrolling sideways, and a desktop window shows the whole line.
  open('B');
  await until(() => title() === '会话B', 'B did not open');
  check(!document.querySelector('#width'), 'the width toggle is still on the page');
  const block = document.createElement('div');
  block.className = 'block agent'; block.innerHTML = '<pre>' + '0'.repeat(100) + '</pre><pre>0</pre>';
  document.querySelector('#log').append(block);
  const [long, short] = block.querySelectorAll('pre');
  check(long.scrollWidth <= long.clientWidth, 'a 100-column line overflows sideways');
  check(document.body.classList.contains('wide') || long.getBoundingClientRect().height > short.getBoundingClientRect().height,
    'a phone did not wrap a 100-column line');
  block.remove();

  // The user's message stays one bubble when it starts with "1." or has indented lines; a menu's "❯ 1." row
  // (its key hint follows) stays with the agent's question.
  output.B = ['b9', '❯ 1. 第一项\n  2. 第二项\n     缩进的补充说明\n\n⏺ 收到\n\n❯ 看这个：\n  code line\n      indented code\n  只回复收到' +
    '\n\n⏺ 收到\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel · Tab to amend'];
  await until(() => message().includes('Esc to cancel'), 'B did not render the message fixture');
  const bubbles = [...document.querySelectorAll('#log .block.user')].map((b) => b.dataset.text);
  check(JSON.stringify(bubbles) === JSON.stringify(['1. 第一项\n2. 第二项\n   缩进的补充说明', '看这个：\ncode line\n    indented code\n只回复收到']),
    'user bubbles are split wrongly: ' + JSON.stringify(bubbles));

  // Over a slow link a chat opens with the end of its pane, then the full scrollback; afterwards polls bring
  // only what changed. Reopening checks in the background unless the list already knows there is a new reply.
  if (!document.body.classList.contains('wide')) document.querySelector('#back').click();
  rows.D = {name: 'D', nickname: '长会话', agent: 'claude', agent_label: 'Claude', created: 4, state: 'busy'};
  output.D = ['d1', '旧的开头\n中间\n结尾'];
  partials.D = '结尾';
  await until(() => card('D'), 'D was not listed');
  const logText = () => [...document.querySelectorAll('#log .block')].map((b) => b.dataset.text).join('\n');
  pending = defer('D', 'output', (call) => !call.first);
  open('D');
  await until(() => pending.release, 'the full scrollback was not asked for after the end of the pane');
  check(activeCalls('D')[0].first && logText() === '结尾', 'D did not open with the end of its pane: ' + logText());
  check(pending.call.since === undefined && !pending.call.first, 'the follow-up was not a full request');
  pending.release({session: rows.D, version: 'd1', text: output.D[1]});
  await until(() => logText() === output.D[1], 'the full scrollback did not replace the end of the pane');
  patches.D = {d1: ['d2', {drop: 1, keep: 2, tail: ['新的结尾']}]};
  output.D = ['d2', '中间\n结尾\n新的结尾'];
  await until(() => logText() === output.D[1], 'a patch was not applied to the copy on the page: ' + logText());
  document.querySelector('#back').click();
  patches.D.d2 = ['d3', {drop: 0, keep: 3, tail: ['再一行']}];
  output.D = ['d3', '中间\n结尾\n新的结尾\n再一行'];
  rows.D.reply = {scope: 'D', id: 'new', at: Date.now()};
  await until(() => dot('D'), 'the new reply on D did not get an unread dot');
  pending = defer('D');
  open('D');
  await until(() => pending.release, 'reopening D did not poll');
  check(pending.call.since === 'd2' && logText() === '', 'reopened D showed its stale copy before the answer: ' + logText());
  pending.release({session: rows.D, version: 'd3', patch: patches.D.d2[1]});
  await until(() => logText() === output.D[1], 'the reopened chat did not apply its patch');
  // The already-read conversation is visible even on a slow link. An unchanged response does not redraw it.
  if (!document.body.classList.contains('wide')) document.querySelector('#back').click();
  await until(() => !dot('D'), 'the viewed reply still has an unread dot');
  pending = defer('D');
  open('D');
  await until(() => pending.release, 'reopening unchanged D did not poll');
  check(pending.call.since === 'd3' && logText() === output.D[1], 'reopened unchanged D waited for the answer');
  const blockOnReopen = document.querySelector('#log .block');
  const next = defer('D');
  pending.release({session: rows.D, version: 'd3'});
  await until(() => next.release, 'polling stopped after the unchanged response');
  check(logText() === output.D[1] && document.querySelector('#log .block') === blockOnReopen, 'the unchanged response redrew the conversation');
  next.release({session: rows.D, version: 'd3'});
  // A reply is known to be newer, but the Mac cannot be reached: fall back to the last copy with a warning.
  document.querySelector('#back').click();
  rows.D.reply = {scope: 'D', id: 'new-offline', at: Date.now()};
  await until(() => dot('D'), 'the next reply on D did not get an unread dot');
  pending = defer('D');
  open('D');
  await until(() => pending.release, 'reopening D offline did not poll');
  pending.fail(new TypeError('Failed to fetch'));
  await until(() => logText() === output.D[1] && document.querySelector('#status').textContent.includes('连接中断'), 'offline D did not fall back to its last copy');
  document.querySelector('#back').click();
  rows.G = {name: 'G', nickname: 'Antigravity', agent: 'agy', agent_label: 'Antigravity', created: 2, state: 'idle'};
  output.G = ['g1', 'Gemini 的完整回复'];
  await until(() => card('G'), 'Antigravity card did not show up');
  open('G');
  await until(() => message().includes(output.G[1]), 'Antigravity reply did not render');
  check(commands.hidden, 'native commands active in AGY');
  rows.G.state = 'busy'; rows.G.draft_answer = '<img src=x>测试预览';
  const preview = document.querySelector('#draft-answer');
  await until(() => preview.textContent.includes('测试预览'), 'draft missing');
  check(!preview.children.length && !message().includes('测试预览') && !dot('G'), 'draft entered history');
  rows.G.state = 'idle'; delete rows.G.draft_answer;
  await until(() => preview.hidden && !preview.textContent, 'draft not cleared');
  check(!document.querySelector('#model').disabled && !document.querySelector('#effort').disabled && !usageButton.hidden,
    'Antigravity model, effort or quota unavailable');
  for (const [kind, id] of [['model', 'gemini-test'], ['effort', 'high']]) {
    document.querySelector('#' + kind).click();
    const pick = () => document.querySelector('#sheet-body .options button[data-id="' + id + '"]');
    await until(pick, 'missing AGY ' + kind);
    pick().click();
    await until(() => document.querySelector('#chat-sub').textContent.includes(id), 'AGY header did not update: ' + kind);
    document.querySelector('#' + kind).click();
    await until(() => pick()?.classList.contains('current'), 'AGY current ' + kind + ' not marked');
    document.querySelector('#sheet-actions button').click();
  }
  usageButton.click();
  await until(() => usageText().includes('Gemini & Co · 5 小时额度 · 剩余 62.5% · 距离刷新 1 小时 15 分钟'), 'AGY quota missing');
  check(usageReads.at(-1) === 'GET:agy' && usageText().includes('Antigravity 账号额度') &&
    usageText().includes('剩余额度未提供') && !/NaN|Claude|Codex/.test(usageText()), 'wrong AGY account details');
  document.querySelector('#sheet-actions button').click();
  check(document.querySelector('#mic').hidden && document.querySelector('#attach').hidden, 'AGY exposed attachments or voice without a transcription engine');
  check(!document.querySelector('#new').disabled && !document.querySelector('[data-key="Escape"]').hidden, 'Antigravity new/cancel controls were disabled');
  check(document.querySelector('[data-key="Enter"]').hidden, 'Antigravity exposed unrelated terminal keys');
  const login = document.querySelector('#agy-login');
  check(!login.hidden && login.offsetHeight === usageButton.offsetHeight, 'AGY login not aligned with quota');
  login.click();
  await until(() => document.querySelector('#agy-code'), 'AGY login dialog missing');
  check(document.querySelector('#agy-code').type === 'password' &&
    document.querySelector('#sheet-body a').hostname === 'accounts.google.com', 'insecure AGY prompt');
  closeSheet();
  await until(() => calls.some(c => c.op === 'cancel'), 'cancel did not terminate the login');
  document.querySelector('#back').click();
  location.hash = 'agy-login=G:2';
  await until(() => document.querySelector('#sheet').open && document.querySelector('#agy-code'), 'Telegram link did not open AGY login');
  document.querySelector('#agy-code').value = 'fake-code';
  document.querySelector('#agy-code').dispatchEvent(new Event('input'));
  document.querySelector('#sheet-actions .primary').click();
  await until(() => usageText().includes('已登录'), 'AGY login failed');
  check(calls.some(c => c.op === 'finish') && !document.querySelector('#agy-code') &&
    !message().includes('fake-code') && !location.hash && !localStorage.getItem('fake-code'), 'AGY code left in chat');
  closeSheet();
  rows.G.agy_native = true;
  await until(() => !document.querySelector('#attach').hidden, 'native AGY cannot attach files');
  rows.G.agy_unavailable = true;
  await until(() => document.querySelector('#send').disabled && document.querySelector('#new').disabled,
              'native terminal takeover is not read-only');
  rows.G.agy_unavailable = false;
  await until(() => !document.querySelector('#send').disabled, 'native terminal control not returned');
  document.querySelector('#back').click();
  document.querySelector('#create-open').click();
  const selectAgent = document.querySelector('#new-agent'), folder = document.querySelector('#new-project');
  check(Array.from(selectAgent.options).some(o => o.value === 'assistant'), 'no private creation option');
  check(!folder.offsetWidth, 'project picker shown for Pi');
  selectAgent.value = 'assistant'; selectAgent.dispatchEvent(new Event('change'));
  check(!folder.offsetWidth && document.querySelector('#sheet-note').textContent.includes('本机文件'),
    'new assistant should describe native access');
  selectAgent.value = 'agy'; selectAgent.dispatchEvent(new Event('change'));
  check(folder.offsetWidth === document.querySelector('#new-nick').offsetWidth && folder.offsetWidth > 0 &&
    folder.list.options[0].value === '/tmp/demo' && !folder.value, 'project picker layout or implicit selection');
  closeSheet();
  Object.assign(rows.P, {private:true, agent_label:'AgentsBot',model_provider:'openai-codex', run:'private-run', binding:'private-binding'});
  visibility(true); visibility(false);
  await until(() => card('P')?.textContent.includes('AgentsBot') && list.textContent.includes('工作会话'), 'groups missing');
  check(card('P').offsetWidth === card('A').offsetWidth && getComputedStyle(card('P')).padding === getComputedStyle(card('A')).padding,
    'assistant card layout differs from work');
  card('P').click();
  const memory = document.querySelector('#memory');
  await until(() => title() === rows.P.nickname && !memory.hidden, 'no private memory control');
  check(memory.offsetHeight === document.querySelector('#commands').offsetHeight, 'different toolbar heights');
  const beforeView=recoveryCalls.length;
  usageButton.click();
  await until(()=>usageText().includes('切到 B，立即继续'),'no private quota switch');
  check(usageText().includes('距离刷新') && usageText().includes('只等 A') && recoveryCalls.length===beforeView,'opening quota changed selection');
  const switchButton=document.querySelector('[data-recover="switch:offer"]');
  check(switchButton.offsetHeight===document.querySelector('[data-recover="cancel_timer"]').offsetHeight,'quota action heights');
  switchButton.click();
  await until(()=>recoveryCalls.length===beforeView+1 && !document.querySelector('#sheet').open,'switch did not submit once');
  check(recoveryCalls.at(-1).id==='handoff' && recoveryCalls.at(-1).action==='switch:offer','wrong switch reference');
  recoveryCalls=[];
  memory.click();
  await until(() => usageText().includes('PRIVATE-RULE'), 'no suggestion');
  check(!document.querySelector('#sheet-body img'), 'suggestion markup injection');
  document.querySelector('#sheet-body button').click();
  await until(() => calls.some(c => c.action === 'memory' && c.body.action === 'approve' && c.body.digest === 'd'),
    'no digest on approval');
  const historyButton = label => [...document.querySelectorAll('#sheet button')].find(b => b.textContent === label);
  await until(() => historyButton('查历史'), 'missing search');
  historyButton('后台与模型').click();
  await until(()=>historyButton('修改轻量') && historyButton('停止本次'), 'missing private jobs controls');
  check(!document.querySelector('#sheet img') && historyButton('暂停计划').offsetHeight===historyButton('停止本次').offsetHeight,
        'inconsistent job controls');
  check(historyButton('切到 B，恢复后继续').offsetHeight===historyButton('停止本次').offsetHeight,'job choice size');
  check(historyButton('进化设置').offsetHeight===historyButton('修改日常').offsetHeight && historyButton('恢复跟随默认'),
        'inconsistent evolution controls');
  historyButton('进化设置').click();
  check(document.querySelector('#learn-gap').value==='120' && document.querySelector('#learn-idle').value==='30',
        'wrong defaults');
  document.querySelector('#learn-gap').value='360';
  historyButton('保存').click();
  await until(()=>calls.some(c=>c.body?.op==='learning' && c.body.revision===8 && c.body.gapMinutes===360 &&
        c.body.idleMinutes===30 && c.body.enabled===true),'save learning policy');
  await until(()=>historyButton('修改轻量'),'missing controls after save');
  historyButton('修改轻量').click();
  check(document.querySelector('#profile-level').value==='high','light default not independent');
  historyButton('跟随日常').click();
  await until(()=>calls.some(c=>c.body?.op==='profile' && c.body.clear && c.body.revision===3),'profile revision');
  await until(()=>historyButton('修改日常'),'missing profile result');
  historyButton('返回记忆').click();
  await until(()=>historyButton('查历史'),'return to memory');
  const composer = document.querySelector('#input');
  composer.value = '原草稿';
  historyButton('查历史').click();
  document.querySelector('#history-q').value = '青竹';
  historyButton('查找').click();
  await until(() => historyButton('看上下文'), 'no history');
  check(!document.querySelector('#sheet img') && historyButton('看上下文').offsetHeight === historyButton('引用到输入框').offsetHeight,
        'unsafe text or mismatched history controls');
  historyButton('看上下文').click();
  await until(() => historyButton('引用到输入框'), 'missing context');
  historyButton('引用到输入框').click();
  await until(() => composer.value.includes('青竹'), 'missing quote');
  check(composer.value.startsWith('原草稿') && composer.value.includes('我说'), 'lost draft or author');
  memory.click();
  await until(() => historyButton('查历史'), 'no search menu');
  historyButton('查历史').click();
  document.querySelector('#history-q').value = '茶叶';
  historyButton('查知识库').click();
  await until(() => historyButton('看上下文'), 'no knowledge result');
  check(historyButton('联合检索') && !historyButton('仅我说的') && !document.querySelector('#sheet img'),
    'wrong knowledge scope or markup');
  check(historyButton('联合检索').offsetHeight === historyButton('看上下文').offsetHeight,'different search buttons');
  historyButton('引用到输入框').click();
  await until(() => composer.value.includes('demo.md'), 'knowledge quote lost');
  check(composer.value.includes('原草稿') && composer.value.includes('经验库'), 'missing provenance');
  composer.value = '';
  document.querySelector('#back').click();
  document.querySelector('#home-menu-open').click();
  const skills = document.querySelector('#private-skills'), review = document.querySelector('#global-review');
  check(!skills.hidden && skills.offsetHeight === review.offsetHeight && skills.offsetWidth === review.offsetWidth, 'skills entry differs');
  skills.click();
  await until(() => historyButton('发现经验'), 'no skill center');
  check(document.querySelector('#sheet-body').textContent.includes('读书笔记') && !document.querySelector('#sheet img'),'unsafe skills');
  const skillHeight = historyButton('发现经验').offsetHeight;
  check(historyButton('修改原件').offsetHeight === skillHeight,'inconsistent source button');
  historyButton('修改原件').click();
  const editor = document.querySelector('#skill-source-text');
  editor.value += '丙';
  historyButton('保存原件').click();
  await until(() => document.querySelector('#sheet-note').textContent === '原件已变化','no source conflict');
  check(!editor.disabled && editor.value.endsWith('丙') && calls.some(c => c.action==='save-source' &&
    c.base==='v1' && c.text==='甲\r\n乙丙'), 'lost draft or revision');
  closeSheet();
  document.querySelector('#home-menu-open').click();
  check(!document.querySelector('#global-review').hidden,'missing global inbox');
  document.querySelector('#global-review').click();
  await until(() => historyButton('选范围'), 'no global scope');
  check(skillHeight === historyButton('复盘一次').offsetHeight,'skill buttons must match review');
  check(historyButton('复盘一次') && !historyButton('批准') && !document.querySelector('#sheet img'),'unsafe conflict');
  historyButton('选范围').click();
  check(document.querySelector('#review-scope').value === 'all', 'missing scope');
  historyButton('预览').click();
  await until(() => historyButton('选范围'), 'no global preview');
  closeSheet();
  document.querySelector('#home-menu-open').click();
  const archives = document.querySelector('#archives');
  check(archives && archives.offsetHeight===review.offsetHeight && archives.offsetWidth===review.offsetWidth,'missing or inconsistent archive entry');
  archives.click();
  await until(() => document.querySelectorAll('#archive-results button').length===2,'archive not loaded');
  const filter = document.querySelector('#archive-filter');
  check(!document.querySelector('#sheet img') && document.querySelector('#archive-results button:disabled'), 'archive unsafe or stale');
  filter.value='助手'; filter.dispatchEvent(new Event('input'));
  const found = document.querySelectorAll('#archive-results button');
  check(found.length===1 && found[0].textContent.includes('旅行') && found[0].offsetWidth<=document.querySelector('#sheet').clientWidth, 'archive filtering/width');
  found[0].click();
  await until(() => recoveryCalls.length===1 && !document.querySelector('#sheet').open && state.view==='chat','archive not opened');
  check(recoveryCalls[0].id==='old' && recoveryCalls[0].action==='reopen','wrong archive');
  recoveryCalls=[]; document.querySelector('#back').click();
  history.replaceState(null,'','#quota');
  visibility(true); visibility(false);
  await until(()=>historyButton('切到 B，恢复后继续'),'mail link cannot find waiting job');
  check(!recoveryCalls.length && historyButton('只等 A'),'mail preview triggered a choice');
  closeSheet();
  // Verify Work Bot Codex/Pi global one-click switch & unbind in Web UI.
  window.__pairedAccounts = true; window.__activeSlot = 'A';
  open('B');
  await until(() => title() === rows.B.nickname, 'failed to reopen work codex session B');
  usageButton.click();
  await until(() => usageText().includes('全站默认账号 A') && historyButton('一键切到 B（全站）'), 'missing global switch button');
  historyButton('一键切到 B（全站）').click();
  await until(() => usageText().includes('已切到账号 B'), 'global switch to B failed');
  historyButton('查看额度').click();
  await until(() => usageText().includes('全站默认账号 B') && historyButton('一键切到 A（全站）') && historyButton('解绑账号 B'), 'switched state not shown');
  historyButton('解绑账号 B').click();
  await until(() => historyButton('确认解绑'), 'missing unbind confirmation');
  historyButton('确认解绑').click();
  await until(() => usageText().includes('已解绑账号 B'), 'unbind failed');
  document.querySelector('#sheet').close();
  document.querySelector('#back').click();
  recoveries = [{id:'opaque', title:'Pi · 上次任务', note:'原话题已保留', actions:{resume:'恢复原对话', fresh:'新建对话'}}];
  visibility(true); visibility(false);
  await until(() => document.querySelector('[data-recovery]'), 'offline card missing');
  const offline = document.querySelector('[data-recovery]');
  check(offline.matches('button.card') && offline.offsetWidth <= list.clientWidth &&
    getComputedStyle(offline).fontSize === getComputedStyle(card('A')).fontSize, 'recovery layout differs from active cards');
  offline.click();
  document.querySelector('[data-recover="fresh"]').click();
  check(usageText().includes('空白对话') && !recoveryCalls.length, 'fresh needs explicit confirmation');
  closeSheet(); offline.click();
  document.querySelector('[data-recover="resume"]').click();
  await until(() => title() === rows.A.nickname && !document.querySelector('[data-recovery]'), 'did not open restored session');
  check(recoveryCalls.length === 1 && recoveryCalls[0].action === 'resume' && recoveryCalls[0].id === 'opaque',
        'resume request changed or duplicate');
}
function checkTextSize(offset, chat = false) {
  const sizes = {'#home h1': 17, '.card b': 16, '.card .muted': 13, '.card .preview': 13, '.card .tag': 12};
  if (chat) sizes['#log pre'] = 12.5;
  for (const [selector, baseline] of Object.entries(sizes)) {
    const size = getComputedStyle(document.querySelector(selector)).fontSize;
    check(size === `${baseline + offset}px`, `${selector} has size ${size}, expected ${baseline + offset}px`);
  }
}
function adjustTextSize(view, step) {
  const button = document.querySelector(`#${view} [data-font-step="${step}"]`);
  const rect = button?.getBoundingClientRect();
  check(rect?.width > 0 && rect.right <= innerWidth, `font step ${step} is not visible on ${view}`);
  button.click();
}
window.addEventListener('load', async () => {
  const result = document.body.appendChild(document.createElement('pre'));
  result.id = 'browser-result';
  try {
    const reloaded = sessionStorage.getItem('fontReload');
    await until(() => card('B'), 'session list did not load for font test');
    checkTextSize(reloaded ? 2 : 0);
    if (!reloaded) {
      adjustTextSize('home', -1);
      checkTextSize(-1);
      adjustTextSize('home', 1);
      adjustTextSize('home', 1);
    }
    open('B');
    await until(() => message().includes('B 的旧回复'), 'font test chat did not render');
    checkTextSize(reloaded ? 2 : 1, true);
    if (!reloaded) {
      adjustTextSize('chat', -1);
      checkTextSize(0, true);
      adjustTextSize('chat', 1);
      checkTextSize(1, true);
      adjustTextSize('chat', 1);
    }
    document.querySelector('#back').click();
    check(document.querySelector('#home.on'), 'font test did not return to home');
    checkTextSize(2);
    if (!reloaded) {
      sessionStorage.setItem('fontReload', '1');
      location.reload();
      return;
    }
    await run();
    result.textContent = 'PASS';
  } catch (error) { result.textContent = 'FAIL ' + error.message; }
});
</script>
"""


def main():
    chrome = (os.environ.get('CHROME_BIN') or shutil.which('google-chrome')
              or '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    if not Path(chrome).is_file():
        raise SystemExit('Install Google Chrome or set CHROME_BIN to its executable.')
    html = (ROOT / 'static/index.html').read_text()
    html = html.replace('<script src="/app.js"></script>', HARNESS + '<script src="app.js"></script>')
    with tempfile.TemporaryDirectory(prefix='agentchat-race-') as directory:
        path = Path(directory)
        (path / 'index.html').write_text(html)
        shutil.copyfile(ROOT / 'static/app.js', path / 'app.js')
        for width, label in [(1200, 'desktop'), (375, 'mobile layout')]:
            result = subprocess.run([
                chrome, '--headless=new', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                f'--user-data-dir={path / str(width)}', f'--window-size={width},820',
                '--virtual-time-budget=72000', '--dump-dom', (path / 'index.html').as_uri(),
            ], capture_output=True, text=True, timeout=30, check=True)
            marker = re.search(r'<pre id="browser-result">(.*?)</pre>', result.stdout)
            status = marker.group(1) if marker else 'no browser result'
            print(f'{label} ({width}px): {status}', flush=True)
            if status != 'PASS':
                raise SystemExit(1)


if __name__ == '__main__':
    main()
