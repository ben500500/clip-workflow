import { spawn } from 'node:child_process';
import fs from 'node:fs';
const TOK = fs.readFileSync('/tmp/.tok163','utf8').trim();
const chrome = spawn('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', ['--headless=new','--remote-debugging-port=9347','--user-data-dir=/tmp/asset-shot-profile-wall','--window-size=1440,900','about:blank'], {stdio:'ignore'});
let ws; const pending = new Map(); let id=0;
const send=(m,p={})=>new Promise((res,rej)=>{const i=++id;pending.set(i,{res,rej});ws.send(JSON.stringify({id:i,method:m,params:p}))});
const sleep=(ms)=>new Promise(r=>setTimeout(r,ms));
const js=async(e)=>{const r=await send('Runtime.evaluate',{expression:e,awaitPromise:true,returnByValue:true});if(r.exceptionDetails)throw new Error(JSON.stringify(r.exceptionDetails).slice(0,200));return r.result?.value};
const shot=async(n)=>{const {data}=await send('Page.captureScreenshot',{format:'png'});fs.writeFileSync('/tmp/shots-wall-compose/163r3-'+n+'.png',Buffer.from(data,'base64'))};
try{
  let t=null; for(let i=0;i<40&&!t;i++){try{const l=await (await fetch('http://127.0.0.1:9347/json')).json();t=l.find(x=>x.type==='page')}catch{}; if(!t)await sleep(250)}
  ws=new WebSocket(t.webSocketDebuggerUrl); await new Promise(r=>ws.onopen=r);
  ws.onmessage=(ev)=>{const m=JSON.parse(ev.data); if(m.id&&pending.has(m.id)){const p=pending.get(m.id);pending.delete(m.id);p.res(m.result)}};
  await send('Page.enable');
  await send('Page.navigate',{url:'http://127.0.0.1:16331/assets'}); await sleep(1500);
  await js("localStorage.setItem('auth_token', '"+TOK+"')");
  await send('Page.navigate',{url:'http://127.0.0.1:16331/assets'}); await sleep(3200);
  await js("(()=>{const t=Array.from(document.querySelectorAll('.ant-tabs-tab')).find(x=>x.textContent.includes('成片墙'));t&&t.click();return 1})()"); await sleep(3400);
  const g=await js("(()=>{const rows=Array.from(document.querySelectorAll('div[role=\"button\"]')); return JSON.stringify({n:rows.length, first:(rows[0]?.textContent||'').slice(0,50)})})()");
  console.log('groups:', g);
  await js("(()=>{const rows=Array.from(document.querySelectorAll('div[role=\"button\"]')); rows[0]&&rows[0].click(); return 1})()"); await sleep(4200);
  const c=await js("(()=>{const bs=Array.from(document.querySelectorAll('.ant-checkbox-input')); return JSON.stringify({n:bs.length, first:(bs[0]?.closest('div')?.parentElement?.textContent||'').slice(0,70)})})()");
  console.log('checkboxes:', c);
  await js(`(()=>{const bs=Array.from(document.querySelectorAll('.ant-checkbox-input')); const hit=bs.find(x=>{let el=x; for(let k=0;k<8&&el;k++){el=el.parentElement; if(el && /AS-92A78737/.test(el.textContent||'') && /720x1280/.test(el.textContent||'')) return true} return false}); hit&&hit.click(); return hit?'clicked':'no-match'})()`); await sleep(1400);
  await js("(()=>{const b=Array.from(document.querySelectorAll('button')).find(x=>x.textContent.includes('转去拼接')); b&&b.click(); return 1})()"); await sleep(2400);
  const dump=await js("(()=>{const m=document.querySelector('.ant-modal'); const body=document.body.innerText; return JSON.stringify({modal: m?m.innerText.slice(0,600):'NO-MODAL', toast: (body.match(/(列表加载失败|加载失败|失败[^\n]{0,60})/)||[])[0]||null})})()");
  const parsed=JSON.parse(dump);
  fs.writeFileSync('/tmp/modal_dump163r3.txt', parsed.modal);
  console.log('toast:', parsed.toast);
  const groups=(dump.match(/(选点历史｜[^\n]{1,60}|切片历史｜[^\n]{1,60})/g)||[]).slice(0,8);
  console.log('分组(前8):', JSON.stringify(groups));
  await shot('single-list');
  ws.close(); chrome.kill(); process.exit(0);
}catch(e){console.error('ERR', e.message); try{ws&&ws.close()}catch{}; chrome.kill(); process.exit(1)}
