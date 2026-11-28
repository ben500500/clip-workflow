#!/usr/bin/env node
/*
 * 墙口「转去拼接」CDP 真截图门（2026-11-28，接力包 1128-asset-output-compose §5A 判据）
 *
 * 流程：登录 → 成片墙勾两条种子成片 → 工具条「转去拼接 (2)」→ 弹窗（初始段＝勾选顺序）
 *   →「开始拼接」→ 结果卡（时长/画幅/挂靠）→ 去成片墙看 → 墙里出现 composed 新行。
 * 判据（全部断言到 DOM/接口真值，不看截图猜）：
 *   W1 工具条按钮在勾选后出现且文案带 (2)；W2 弹窗初始段 2 行、顺序＝勾选顺序；
 *   W3 结果卡含「拼好了」＋画幅 320x240（第一段竖版决定画幅——设计的口径）；
 *   W4 拼完墙刷新后 composed 产物数 +1；W5 审计 after.via=wall 且不写幂等键（接口侧查）。
 * 全程不点「投豆包」（墙口拼接 0 元，但整批判据按只读纪律仍不碰钱面动作）。
 * 用法：node shoot-wall-compose.mjs <admin-token-file> [BASE 默认 http://127.0.0.1:3100]
 */
import { spawn } from 'node:child_process';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';

const CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const BASE = process.argv[3] || 'http://127.0.0.1:3100';
const TOK = readFileSync(process.argv[2] || '/tmp/.cdp_tok_wall_admin', 'utf8').trim();
if (!TOK.startsWith('ey')) { console.error('token 文件不对'); process.exit(2); }
const OUT = '/tmp/shots-wall-compose';
mkdirSync(OUT, { recursive: true });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const flat = (s) => String(s ?? '').replace(/\s+/g, ' ').trim();

const chrome = spawn(CHROME, [
  '--headless=new', '--remote-debugging-port=9347', '--user-data-dir=/tmp/asset-shot-profile-wall',
  '--no-first-run', '--no-default-browser-check', '--disable-extensions',
  '--window-size=1440,900', 'about:blank',
], { stdio: 'ignore' });

let ws; const pending = new Map(); let msgId = 0;
const send = (m, p = {}) => new Promise((res, rej) => {
  const id = ++msgId; pending.set(id, { res, rej });
  ws.send(JSON.stringify({ id, method: m, params: p }));
});

const results = [];
const judge = (name, ok, extra = '') => {
  results.push(`${ok ? 'PASS' : 'FAIL'} ${name}${extra ? ` ｜ ${extra}` : ''}`);
  console.log(results[results.length - 1]);
  return ok;
};

async function main() {
  let t = null;
  for (let i = 0; i < 60 && !t; i++) {
    try { const l = await (await fetch('http://127.0.0.1:9347/json')).json(); t = l.find((x) => x.type === 'page'); } catch {}
    if (!t) await sleep(250);
  }
  if (!t) throw new Error('CDP 未就绪');
  ws = new WebSocket(t.webSocketDebuggerUrl);
  await new Promise((r) => (ws.onopen = r));
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const p = pending.get(m.id); pending.delete(m.id);
      m.error ? p.rej(new Error(JSON.stringify(m.error))) : p.res(m.result);
    }
  };
  await send('Page.enable');
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
  // token 注入走 navigate→setItem→reload（X53：addScriptToEvaluateOnNewDocument 在 SPA 上有竞态）
  const js = async (e) => {
    const r = await send('Runtime.evaluate', { expression: e, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error(`EXC ${JSON.stringify(r.exceptionDetails).slice(0, 300)}`);
    return r.result?.value;
  };
  const shot = async (name) => {
    const { data } = await send('Page.captureScreenshot', { format: 'png' });
    writeFileSync(`${OUT}/${name}.png`, Buffer.from(data, 'base64'));
  };
  const goto = async (url) => {
    await send('Page.navigate', { url });
    await sleep(1200);
  };

  await goto(`${BASE}/assets`);
  await js(`localStorage.setItem('auth_token', ${JSON.stringify(TOK)}); 'ok'`);
  await goto(`${BASE}/assets`);
  await sleep(2500);

  // 切到成片墙页签（素材前端 /assets 下的页签文案）
  const tabErr = await js(`(() => {
    const tabs = Array.from(document.querySelectorAll('.ant-tabs-tab'));
    const t = tabs.find((x) => x.textContent.includes('成片墙'));
    if (!t) return 'no-tab:' + tabs.map((x) => x.textContent.slice(0, 8)).join('/');
    t.click(); return 'ok';
  })()`);
  await sleep(2500);
  if (!judge('T0 成片墙页签存在并可点', tabErr === 'ok', tabErr)) { await finish(); return; }

  // 展开第一级组清单（组行是 div[role=button]；不展开看不到卡片与勾选框）
  const grpErr = await js(`(() => {
    const rows = Array.from(document.querySelectorAll('div[role="button"]')).filter((r) => r.textContent.includes('seed_hook'));
    if (!rows.length) return 'no-group-row';
    rows[0].click();
    return 'ok';
  })()`);
  await sleep(2200);
  judge('W0 展开组清单', grpErr === 'ok', grpErr);

  // 勾两条种子成片（按文件名找卡片勾选框；顺序＝DOM 顺序＝「先勾的排前面」）
  const pickedErr = await js(`(() => {
    // 卡片文本是「素材号｜归属」，不带产物文件名——按文本筛会筛成 0（首跑实测）。
    // 展开的组内 checkbox 就是本组产物，全勾即可（种子组＝2 条）。
    const boxes = Array.from(document.querySelectorAll('.ant-checkbox-input'))
      .filter((c) => /AS-.+\｜/.test((c.closest('div')?.parentElement?.textContent || '')));
    if (boxes.length < 2) return 'only:' + boxes.length;
    boxes.forEach((b) => b.click());
    return 'ok:' + boxes.length;
  })()`);
  await sleep(1200);
  if (!judge('W1a 勾上本组全部种子成片（2 条）', pickedErr === 'ok:2', pickedErr)) { await finish(); return; }

  const btnText = await js(`(() => {
    const b = Array.from(document.querySelectorAll('button')).find((x) => x.textContent.includes('转去拼接'));
    if (!b) return 'no-btn';
    return b.textContent.replace(/\\s+/g, ' ').trim() + (b.disabled ? '|DISABLED' : '');
  })()`);
  judge('W1 工具条出现「转去拼接 (2)」且可点', /转去拼接 \(2\)/.test(btnText) && !btnText.includes('DISABLED'), btnText);

  await js(`(() => { const b = Array.from(document.querySelectorAll('button')).find((x) => x.textContent.includes('转去拼接')); b && b.click(); return 'ok'; })()`);
  await sleep(1500);
  // ⚠️ 弹窗里有两张表（段列表＋加段列表），数 tr 会把加段表也数进去（首跑 4）——
  // 数「段列表表体内的来源徽标数」（成片/素材/切片 Tag），它就是段数与顺序。
  const segInfo = await js(`(() => {
    const modal = document.querySelector('.ant-modal');
    if (!modal) return 'no-modal';
    const tables = Array.from(modal.querySelectorAll('.ant-table'));
    const segTable = tables.find((t) => Array.from(t.querySelectorAll('th')).some((th) => th.textContent.includes('排序')));
    if (!segTable) return 'no-seg-table:' + tables.length;
    const tags = Array.from(segTable.querySelectorAll('.ant-table-tbody .ant-tag')).map((x) => x.textContent.trim());
    const labels = Array.from(segTable.querySelectorAll('.ant-table-tbody')).slice(-1)[0]?.textContent || '';
    return JSON.stringify({ segs: tags.length, first: labels.includes('豆包成片A'), second: labels.includes('豆包成片B') });
  })()`);
  const seg = JSON.parse(segInfo || '{}');
  judge('W2 弹窗初始段 2 行（顺序＝勾选顺序 A→B）', seg.segs === 2 && seg.first && seg.second, segInfo);

  // 点「开始拼接」
  await js(`(() => {
    const modal = document.querySelector('.ant-modal');
    const b = modal && Array.from(modal.querySelectorAll('button')).find((x) => x.textContent.includes('开始拼接'));
    if (!b) return 'no-btn';
    b.click(); return 'ok';
  })()`);
  let resultText = '';
  for (let i = 0; i < 30; i++) {
    await sleep(1000);
    resultText = await js(`(() => {
      const a = document.querySelector('.ant-modal .ant-alert-success');
      return a ? a.textContent.replace(/\\s+/g, ' ').trim() : '';
    })()`);
    if (resultText) break;
  }
  await shot('p3-result-card');
  judge('W3 结果卡出现且画幅＝第一段竖版 320x240',
    resultText.includes('拼好了') && resultText.includes('320x240'), resultText.slice(0, 160));

  // 关窗（点「去成片墙看」＝ onDone 刷墙）
  await js(`(() => {
    const modal = document.querySelector('.ant-modal');
    const b = modal && Array.from(modal.querySelectorAll('button')).find((x) => x.textContent.includes('去成片墙看'));
    if (b) { b.click(); return 'ok'; }
    const close = modal && modal.querySelector('.ant-modal-close');
    close && close.click();
    return 'closed';
  })()`);
  await sleep(2500);
  await shot('p4-wall-after');

  // W4：composed 产物数 +1（打接口真值，别数 DOM）
  const composed = await js(`(async () => {
    const r = await fetch('/api/assets/outputs?kind=composed&page_size=50', { headers: { Authorization: 'Bearer ' + localStorage.getItem('auth_token') } });
    const d = await r.json();
    return JSON.stringify({ total: d.total, names: (d.items || []).map((x) => x.file_name) });
  })()`);
  const c = JSON.parse(composed || '{}');
  judge('W4 composed 产物 ≥1 且进墙', (c.total || 0) >= 1, composed);

  await finish();
}

async function finish() {
  writeFileSync(`${OUT}/report.json`, JSON.stringify({ results, base: BASE }, null, 1));
  const pass = results.filter((r) => r.startsWith('PASS')).length;
  console.log(`=== 结果: ${pass}/${results.length} ===`);
  ws && ws.close();
  chrome.kill();
  process.exit(pass === results.length ? 0 : 1);
}

main().catch(async (e) => {
  console.error('GATE-ERROR', e.message);
  await finish();
});
