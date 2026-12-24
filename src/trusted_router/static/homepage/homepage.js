(() => {
"use strict";
const DATA=JSON.parse(document.querySelector("#homepage-data").textContent);
const MIGSRC=DATA.migration.from_sources;
const TRB=DATA.migration.base_url,TRK=DATA.migration.api_key_env;
const escH=t=>t.replace(/&/g,"&amp;").replace(/</g,"&lt;");
function migCode(lang,src){const o=MIGSRC[src];const D=t=>`<span class="del">- ${escH(t)}</span>`,A=t=>`<span class="add">+ ${escH(t)}</span>`,L=t=>`  ${escH(t)}\n`,C=t=>`<span class="cm">  ${escH(t)}</span>\n`;
 if(lang==="py")return L("from openai import OpenAI")+L("import os")+"\n"+L("client = OpenAI(")+D(`    base_url="${o.b}",`)+D(`    api_key=os.environ["${o.k}"],`)+A(`    base_url="${TRB}",`)+A(`    api_key=os.environ["${TRK}"],`)+L(")")+"\n"+L("response = client.chat.completions.create(")+L('    model="z-ai/glm-5.3-flash",')+L('    messages=[{"role": "user", "content": "Hello"}],')+C('    # optional: extra_body={"provider": {"min_privacy": "confidential"}}')+L(")");
 if(lang==="ts")return L('import OpenAI from "openai";')+"\n"+L("const client = new OpenAI({")+D(`  baseURL: "${o.b}",`)+D(`  apiKey: process.env.${o.k},`)+A(`  baseURL: "${TRB}",`)+A(`  apiKey: process.env.${TRK},`)+L("});")+"\n"+L("const res = await client.chat.completions.create({")+L('  model: "z-ai/glm-5.3-flash",')+L('  messages: [{ role: "user", content: "Hello" }],')+C('  // optional: provider: { min_privacy: "zdr" }')+L("});");
 return D(`curl ${o.b}/chat/completions \\`)+D(`  -H "Authorization: Bearer $${o.k}" \\`)+A(`curl ${TRB}/chat/completions \\`)+A(`  -H "Authorization: Bearer $${TRK}" \\`)+L('  -H "Content-Type: application/json" \\')+L(`  -d '{"model": "z-ai/glm-5.3-flash",`)+L(`       "messages": [{"role": "user", "content": "Hello"}]}'`);}
const AGENT=DATA.migration.agent_prompt;

const $ = (selector, root=document) => root.querySelector(selector);
const $$ = (selector, root=document) => [...root.querySelectorAll(selector)];
// Share the existing first-party acquisition pipeline. Only event names leave
// the page; search terms, model IDs, clipboard text and properties remain local.
function track(name, properties={}) {
 document.dispatchEvent(new CustomEvent('trustedrouter:analytics', {detail:{name, properties}}));
 if(navigator.globalPrivacyControl || navigator.doNotTrack==='1')return;
 Promise.resolve().then(()=>fetch('/analytics/events',{
  method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({event:name}),credentials:'same-origin',keepalive:true,
 })).catch(()=>{}); // Telemetry must never interrupt navigation or interaction.
}
let feedbackTimer;
function feedback(message) {
 const el=$('.copy-feedback'); el.textContent=message;
 clearTimeout(feedbackTimer); feedbackTimer=setTimeout(()=>el.textContent='',2400);
}
async function copyText(text, button) {
 button.disabled=true;
 const original=button.innerHTML;
 const originalLabel=button.getAttribute('aria-label');
 try {
  await navigator.clipboard.writeText(text);
  if(button.classList.contains('icon-button')){
   button.innerHTML='<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="m5 12 4 4L19 6"/></svg>';
   button.setAttribute('aria-label','Copied');
  }else button.textContent='Copied';
  feedback('Copied to clipboard');
  setTimeout(()=>{button.innerHTML=original;button.disabled=false;if(originalLabel)button.setAttribute('aria-label',button.title||originalLabel);},1600); return true;
 } catch {
  button.disabled=false;
  feedback('Clipboard unavailable. Select the text and copy it manually.'); return false;
 }
}
$$('.trc .fl button').forEach(button=>button.addEventListener('click',()=>{
 $$('.trc .fl button').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));
 $$('.trc tbody').forEach(t=>t.hidden=t.dataset.f!==button.dataset.f);
 const count=$$('.trc tbody:not([hidden]) tr.hm-row').length;
 $('.trc .cnt').textContent=button.dataset.f==='all'?`Featured · ${count} shown`:`${button.textContent.trim()} · ${count} shown`;
 track('home.catalog_filter',{filter:button.textContent.toLowerCase()});
}));
// Phones: each model is a row that opens. Tapping the row, or its + button,
// shows the model ID and exact prices. Links and info tips work on their own.
const catalogTable=$('.trc .hm-table');
if(catalogTable){
 catalogTable.classList.add('hm-js');
 $$('tr.hm-row',catalogTable).forEach(row=>{
  const button=$('.hm-toggle',row);
  row.addEventListener('click',event=>{
   if(!matchMedia('(max-width:880px)').matches) return;
   if(event.target.closest('a,.tipt')) return;
   const open=!row.classList.contains('is-open');
   row.classList.toggle('is-open',open);
   button.setAttribute('aria-expanded',String(open));
  });
 });
}
// "Newest models" scrolls sideways. Arrows appear only when there is more to see. Reaching an
// end dims its arrow without disabling it, so keyboard focus stays put.
const newestRow=$('#newest-models-row');
if(newestRow){
 const steps=$$('[data-newest-step]');
 const ended=step=>step<0?newestRow.scrollLeft<4:newestRow.scrollLeft+newestRow.clientWidth>newestRow.scrollWidth-4;
 const sync=()=>steps.forEach(button=>{
  button.hidden=newestRow.scrollWidth<=newestRow.clientWidth;
  button.setAttribute('aria-disabled',String(ended(Number(button.dataset.newestStep))));
 });
 steps.forEach(button=>button.addEventListener('click',()=>{
  const step=Number(button.dataset.newestStep);
  if(ended(step))return;
  const card=$('li:last-child',newestRow).offsetWidth;
  const smooth=!matchMedia('(prefers-reduced-motion:reduce)').matches;
  newestRow.scrollBy({left:step*card*Math.max(1,Math.floor(newestRow.clientWidth/card)-1),behavior:smooth?'smooth':'auto'});
 }));
 // Once per page view, so the count is visitors who looked past the first cards.
 let scrolled=false;
 newestRow.addEventListener('scroll',()=>{hideTip();sync();if(!scrolled&&newestRow.scrollLeft>40){scrolled=true;track('home.newest_models_scrolled');}},{passive:true});
 newestRow.addEventListener('click',event=>{if(event.target.closest('[data-newest-model]'))track('home.newest_model_opened');});
 addEventListener('resize',sync);
 sync();
}
$$('[data-alias]').forEach(button=>button.addEventListener('click',async()=>{
 if(await copyText(button.dataset.alias,button)){
  feedback('Copied '+button.dataset.alias);
  track('home.alias_copied',{alias:button.dataset.alias});
 }
}));
let lang='py', source='openai', codeLang='py';
const migration=$('.trm'), pre=$('.mcode');
// Side by side on desktop, the code column sets the block's height. Hold the tallest
// height seen so switching views never moves the page below; reset on resize.
const codeColumn=pre.closest('.r');
let heldHeight=0;
function holdCodeHeight(){
 if(!codeColumn)return;
 if(innerWidth<=1000){heldHeight=0;codeColumn.style.minHeight='';return;}
 heldHeight=Math.max(heldHeight,codeColumn.getBoundingClientRect().height);
 codeColumn.style.boxSizing='border-box';codeColumn.style.minHeight=heldHeight+'px';
}
addEventListener('resize',()=>{heldHeight=0;if(codeColumn)codeColumn.style.minHeight='';});
// Two levels: "Code" or "Agent prompt" first; native pickers belong to Code.
function renderCode(){
 holdCodeHeight();
 const agent=lang==='agent';
 $$('.mode',migration).forEach(b=>{const selected=(b.dataset.mode==='agent')===agent;b.setAttribute('aria-selected',String(selected));b.tabIndex=selected?0:-1;});
 $('#migration-language').value=codeLang;
 $('#migration-source').value=source;
 $('.code-options').hidden=agent;
 pre.setAttribute('aria-labelledby',agent?'mode-tab-agent':'mode-tab-code');
 if(agent){pre.className='mcode prompt';pre.textContent=AGENT;}
 else{pre.className='mcode';pre.innerHTML=migCode(lang,source);}
 $('[data-copycode]').setAttribute('aria-label',agent?'Copy agent prompt':'Copy code');
 $('[data-copycode]').title=agent?'Copy agent prompt':'Copy code';
}
function setLang(value){lang=value;if(value!=='agent')codeLang=value;renderCode();track('home.migration_tab',{tab:value,from:source});}
function tabKeys(buttons,select){
 buttons.forEach((button,index)=>button.addEventListener('keydown',e=>{
  let next;
  if(e.key==='ArrowRight')next=(index+1)%buttons.length;
  if(e.key==='ArrowLeft')next=(index-1+buttons.length)%buttons.length;
  if(e.key==='Home')next=0;if(e.key==='End')next=buttons.length-1;
  if(next!==undefined){e.preventDefault();select(buttons[next]);buttons[next].focus();}
 }));
}
const modeLang=button=>button.dataset.mode==='agent'?'agent':codeLang;
$$('.mode').forEach(button=>button.addEventListener('click',()=>setLang(modeLang(button))));
tabKeys($$('.mode'),button=>setLang(modeLang(button)));
$('#migration-language').addEventListener('change',e=>setLang(e.currentTarget.value));
$('#migration-source').addEventListener('change',e=>{source=e.currentTarget.value;renderCode();track('home.migration_tab',{tab:lang,from:source});});
$('[data-copy]').addEventListener('click',async e=>{if(await copyText(TRB,e.currentTarget))track('home.base_url_copied');});
// The panel's Copy is the shared code block's (window.TRCode, content-layout.js);
// it copies the code as it reads after the change, without the diff marks.
const migrationText=()=>{
 if(lang==='agent')return AGENT;
 const clean=pre.cloneNode(true);$$('.del',clean).forEach(n=>n.remove());$$('.add',clean).forEach(n=>n.append('\n'));
 return clean.textContent.split('\n').map(line=>line.replace(/^[+ ] /,'')).join('\n');
};
// content-layout.js loads after this file; both are deferred, so wire up once the page is parsed.
document.addEventListener('DOMContentLoaded',()=>window.TRCode?.wireCopy($('[data-copycode]'),{text:migrationText,source:()=>pre,status:$('.copy-feedback'),done:'Copied to clipboard',
 fallback:'Clipboard unavailable. Select the text and copy it manually.',resetAfter:1600,
 onCopy:()=>track(lang==='agent'?'home.agent_prompt_copied':'home.code_copied',{tab:lang,from:source})}));
renderCode();
// Hero "Use your agent": copy the agent prompt in place, like a copy button.
// It keeps focus (no disabled state) and its width while it reads "Copied".
// Only if the clipboard is unavailable, open the prompt in the migration
// block so it can be copied by hand.
const heroAgent=$('[data-hero-agent-prompt]');
let heroAgentBusy=false;
heroAgent?.addEventListener('click',async()=>{
 if(heroAgentBusy)return;
 heroAgentBusy=true;
 let copied=false;
 // Start the clipboard write inside the click gesture.
 try{await navigator.clipboard.writeText(AGENT);copied=true;}catch{}
 if(copied){
  const label=heroAgent.innerHTML;
  heroAgent.style.minWidth=heroAgent.offsetWidth+'px';
  heroAgent.textContent='Copied';
  feedback('Agent prompt copied. Paste it into your coding agent.');
  track('home.hero_agent_prompt_copied');
  setTimeout(()=>{heroAgent.innerHTML=label;heroAgent.style.minWidth='';heroAgentBusy=false;},1600);
  return;
 }
 heroAgentBusy=false;
 const example=$('#migration-example');
 if(example)example.open=true;
 setLang('agent');
 pre.focus({preventScroll:true});
 const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches;
 $('#migrate')?.scrollIntoView({behavior:reduce?'auto':'smooth',block:'start'});
 feedback('Could not copy. Select the prompt below and copy it.');
});
const labs=$('.trh .labs');let keyboardInput=false;
document.addEventListener('keydown',()=>{keyboardInput=true;},true);document.addEventListener('pointerdown',()=>{keyboardInput=false;},true);
if(labs){labs.addEventListener('focusin',()=>{labs.classList.toggle('paused',keyboardInput);});labs.addEventListener('focusout',()=>{labs.classList.remove('paused');});}
const tooltip=document.createElement('div');tooltip.className='page-tooltip';tooltip.id='page-tooltip';tooltip.role='tooltip';tooltip.hidden=true;document.body.append(tooltip);
let tipOwner;
function hideTip(){tooltip.hidden=true;tipOwner?.removeAttribute('aria-describedby');tipOwner=null;}
function showTip(element){tipOwner=element;tooltip.textContent=element.dataset.tip;tooltip.hidden=false;element.setAttribute('aria-describedby',tooltip.id);const r=element.getBoundingClientRect(),t=tooltip.getBoundingClientRect();tooltip.style.left=Math.max(12,Math.min(r.left,innerWidth-t.width-12))+'px';tooltip.style.top=(r.top>t.height+16?r.top-t.height-8:r.bottom+8)+'px';}
$$('[data-tip]').forEach(element=>{
 element.addEventListener('pointerenter',()=>showTip(element));element.addEventListener('pointerleave',()=>{if(document.activeElement!==element)hideTip();});element.addEventListener('focus',()=>showTip(element));element.addEventListener('blur',hideTip);element.addEventListener('click',()=>showTip(element));
});
document.addEventListener('keydown',e=>{if(e.key==='Escape')hideTip();});
document.addEventListener('pointerdown',e=>{if(tipOwner&&!tipOwner.contains(e.target))hideTip();});
addEventListener('scroll',hideTip,{passive:true});addEventListener('resize',hideTip);
$$('#faq details').forEach((el,index)=>{
 let wasOpen=el.open;
 el.addEventListener('toggle',()=>{
  if(el.open&&!wasOpen)track('home.faq_opened',{question_index:index});
  wasOpen=el.open;
 });
});
$$('.trc .m a').forEach(a=>a.addEventListener('click',()=>track('home.catalog_row_clicked',{model_id:a.href.split('/models/')[1]})));
// Shared auth-aware chrome replaces signed-in links; delegate so tracking survives.
function trackHomepageCta(event){
 const a=event.target.closest('.button-primary[href="/console/api-keys"]:not(.signin)');
 if(!a)return;
 const module=a.closest('#get-started')?'closing':a.closest('#migrate')?'migration':'hero';
 track('home.cta_clicked.'+module,{module,cta:'api_key'});
}
document.addEventListener('click',trackHomepageCta);

})();
