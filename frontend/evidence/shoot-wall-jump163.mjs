#!/usr/bin/env node
/*
 * 墙口「转去拼接」跳转版门（2026-11-29 用户口径改版）
 *
 * 流程：163 /assets → 成片墙 → 展开组 → 勾 2 条 → 「转去拼接 (2)」→
 *   弹窗（项目分组默认折叠）→ 展开第一组 → 单选一个剧集 → 「去切片详情拼接」
 *   → 跳到主线前端 /episodes/<id> → localStorage.hook_video_<id> 有 hook/ 键 → 钩子角标出现。
 * 判据（全断言 DOM/接口真值）：
 *   J1 弹窗出现且提示「已选 2 条成片」；J2 项目分组默认全折叠；
 *   J3 展开第一组能看到剧集单选；J4 点按钮后 URL 跳到 /episodes/<id>；
 *   J5 hook_video_<id> 并进了 hook/ 前缀的键；J6 切片详情页钩子角标数量 ≥2。
 * 用法：node shoot-wall-jump163.mjs [BASE 默认 http://192.168.1.163] [TOKEN文件 默认 /tmp/.tok163]
 */
import { spawn } from 'node:child_process';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';

const CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const BASE = process.argv[2] || 'http://192.168.1.163';
const TOK = readFileSync(process.argv[3] || '/tmp/.tok163', 'utf8').trim();
if (!TOK.startsWith('ey')) { console.error('token 文件不对'); process.exit(2); }
const OUT = '/tmp/shots-wall-compose';
mkdirSync(OUT, { recursive: true });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const chrome = spawn(CHROME, [
  '--headless=new', '--remote-debugging-port=9349', '--user-data-dir=/tmp/asset-shot-profile-jump',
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
  results.push(`${ok ? 'PASS' : 'FAIL' } ${name}${extra ? ` ｜ ${extra}` : ''}`);
  console.log(results[results.length - 1]);
  return ok;
};

async function main() {
  let t = null;
  for (let i = 0; i < 60 && !t; i++) {
    try { const l = await (await fetch('http://127.0.0.1:9349/json')).json(); t = l.find((x) => x.type === 'page'); } catch {}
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
    await sleep(1500);
  };

  await goto(`${BASE}/assets`);
  await js(`localStorage.setItem('auth_token', ${JSON.stringify(TOK)}); 'ok'`);
  await goto(`${BASE}/assets`);
  await sleep(3000);

  // 切到成片墙（点了要验证真到位——页签晚渲染时盲点会停在素材表，后面全错）
  let tab = '';
  for (let i = 0; i < 4 && !/ok/.test(tab); i++) {
    tab = await js(`(() => {
      const t = Array.from(document.querySelectorAll('.ant-tabs-tab')).find((x) => x.textContent.includes('成片墙'));
      if (!t) return 'no-tab';
      t.click(); return 'ok';
    })()`);
    await sleep(3200);
  }
  if (!judge('J0 成片墙页签可点', tab === 'ok', tab)) return finish();

  // 展开 AS-EEC9FFFE 组（桶里 4/4 活的对象，其他组混着已被清理的老对象；
  // as-hook 对死对象会 502 白话——那是产品正确行为，门只测活数据）
  const grp = await js(`(() => {
    const rows = Array.from(document.querySelectorAll('div[role="button"]')).filter((r) => r.textContent.includes('AS-EEC9FFFE'));
    if (!rows.length) {
      const all = Array.from(document.querySelectorAll('div[role="button"]'));
      if (!all.length) return 'no-group';
      all[0].click(); return 'ok:fallback-first';
    }
    rows[0].click(); return 'ok:eec9fffe';
  })()`);
  // 展开要等到组内卡片真渲染（勾选框一律取**激活页签内**的——整页 DOM 里躺着
  // 其他页签的 checkbox，全局查会点到导入面板的选项框上，角标永远 0）
  let paneBoxes = 0;
  for (let i = 0; i < 16 && !paneBoxes; i++) {
    await sleep(500);
    paneBoxes = await js(`document.querySelectorAll('.ant-tabs-tabpane-active .ant-checkbox-input').length`);
  }
  judge('J0b 展开目标组（组内卡片渲染）', grp.startsWith('ok') && paneBoxes >= 2, `grp=${grp} paneBoxes=${paneBoxes}`);
  // 卡片渲染后有一轮重挂载（数据到达换 DOM），立刻点会被换掉的 fiber 吞掉——等稳再点
  await sleep(2000);

  // 勾 2 条（组内 checkbox；逐条点并等角标数字涨上去——卡片渲染后有一轮重挂载，点了没涨就重试）
  const readCount = `(() => {
    const b = Array.from(document.querySelectorAll('button')).find((x) => x.textContent.includes('转去拼接'));
    return b ? (b.textContent.match(/\\((\\d+)\\)/) || [0, 0])[1] : '-1';
  })()`;
  let pickedCount = 0, pickedErr = '';
  for (let i = 0; i < 2; i++) {
    const before = await js(readCount);
    let after = before;
    for (let attempt = 0; attempt < 3 && Number(after) !== Number(before) + 1; attempt++) {
      await js(`(() => { const bs = document.querySelectorAll('.ant-tabs-tabpane-active .ant-checkbox-input'); if (!bs.length) return 'no-box'; bs[${i}].click(); return 'ok'; })()`);
      await sleep(1000);
      after = await js(readCount);
    }
    if (Number(after) === Number(before) + 1) pickedCount = Number(after);
    else { pickedErr = `click${i}: ${before}->${after}`; break; }
  }
  if (!judge('J0c 勾上 2 条成片（角标递增验证）', pickedCount === 2, pickedErr || `count=${pickedCount}`)) return finish();

  const btn = await js(`(() => {
    const b = Array.from(document.querySelectorAll('button')).find((x) => x.textContent.includes('转去拼接'));
    return b ? b.textContent.replace(/\\s+/g, ' ').trim() : 'no-btn';
  })()`);
  judge('J1 工具条出现「转去拼接 (2)」', /转去拼接 \(2\)/.test(btn), btn);

  await js(`(() => { const b = Array.from(document.querySelectorAll('button')).find((x) => x.textContent.includes('转去拼接')); b && b.click(); return 1 })()`);
  await sleep(2500);

  const modal = await js(`(() => {
    const m = document.querySelector('.ant-modal');
    if (!m) return 'no-modal';
    const alert = m.querySelector('.ant-alert');
    const items = m.querySelectorAll('.ant-collapse-item');
    const active = m.querySelectorAll('.ant-collapse-item-active');
    return JSON.stringify({ alert: alert ? alert.textContent.slice(0, 60) : '', groups: items.length, activeCount: active.length });
  })()`);
  const mo = modal.startsWith('{') ? JSON.parse(modal) : {};
  if (!judge('J1b 弹窗出现且提示已选 2 条', (mo.alert || '').includes('2 条'), modal)) return finish();
  judge('J2 项目分组默认全折叠', mo.groups > 0 && mo.activeCount === 0, `groups=${mo.groups} active=${mo.activeCount}`);
  await shot('jump1-modal-collapsed');

  // 展开第一组 → 单选第一个剧集
  const expand = await js(`(() => {
    const m = document.querySelector('.ant-modal');
    const h = m && m.querySelector('.ant-collapse-header');
    if (!h) return 'no-header';
    h.click(); return 'ok';
  })()`);
  await sleep(1200);
  const radio = await js(`(() => {
    const m = document.querySelector('.ant-modal');
    const rs = m ? Array.from(m.querySelectorAll('.ant-radio-wrapper')) : [];
    if (!rs.length) return 'no-radio';
    rs[0].click();
    return 'ok:' + rs.length;
  })()`);
  await sleep(600);
  judge('J3 展开第一组并单选剧集', expand === 'ok' && String(radio).startsWith('ok:'), `expand=${expand} radio=${radio}`);
  await shot('jump2-modal-picked');

  // 记住选中的剧集 id → 点「去切片详情拼接」→ 等 URL 变成 /episodes/
  const epId = await js(`(() => {
    const m = document.querySelector('.ant-modal');
    const r = m && m.querySelector('.ant-radio-wrapper.ant-radio-wrapper-checked');
    return r ? 'picked' : 'none';
  })()`);
  judge('J3b 有选中剧集', epId === 'picked', epId);

  await js(`(() => {
    const m = document.querySelector('.ant-modal');
    const b = m && Array.from(m.querySelectorAll('button')).find((x) => x.textContent.includes('去切片详情拼接'));
    if (!b) return 'no-btn';
    b.click(); return 'ok';
  })()`);

  let landed = '';
  for (let i = 0; i < 40; i++) {
    await sleep(500);
    landed = await js(`window.location.pathname + window.location.hash`);
    if (/\/episodes\//.test(landed)) break;
  }
  judge('J4 跳到 /episodes/', /\/episodes\//.test(landed), landed);
  await sleep(3000);
  const epPath = await js('window.location.pathname');
  const epIdFromUrl = (epPath.match(/\/episodes\/([^/]+)/) || [])[1] || '';

  // J5：localStorage hook_video_<id> 有 hook/ 键（连同调试：全部 hook_video 键＋当时路径）
  const dbg = await js(`JSON.stringify({ path: location.pathname, hookKeysAll: Object.keys(localStorage).filter((k) => k.startsWith('hook_video')), want: 'hook_video_' + '${epIdFromUrl}' })`);
  console.log('J5 debug:', dbg);
  const hookState = await js(`JSON.stringify(JSON.parse(localStorage.getItem('hook_video_${epIdFromUrl}') || '{}'))`);
  const hs = JSON.parse(hookState || '{}');
  const hookKeys = hs.keys || [];
  judge('J5 钩子键已并进 localStorage（hook/ 前缀）',
    hookKeys.length >= 2 && hookKeys.every((k) => String(k).startsWith('hook/')),
    `${hookKeys.length} keys: ${hookKeys.slice(0, 2).join(',').slice(0, 100)}`);

  // J6：切片详情页钩子角标（Tag 文案「钩子×N」）出现（页面挂载要等，轮询 15s）
  let hookTag = '';
  for (let i = 0; i < 30 && !/钩子×\d/.test(hookTag); i++) {
    await sleep(500);
    hookTag = await js(`(() => {
      const t = Array.from(document.querySelectorAll('.ant-tag')).map((x) => x.textContent.trim());
      return t.find((x) => /钩子×\d/.test(x)) || 'no-tag:' + t.filter((x) => x.includes('钩子')).join('|').slice(0, 60);
    })()`);
  }
  await shot('jump3-episode-detail');
  judge('J6 切片详情钩子角标出现（钩子×2）', /钩子×2/.test(hookTag), hookTag);

  await finish();
}

async function finish() {
  writeFileSync(`${OUT}/report-jump163.json`, JSON.stringify({ results, base: BASE }, null, 1));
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
