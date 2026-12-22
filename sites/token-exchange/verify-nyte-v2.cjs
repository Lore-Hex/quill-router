// Run against a built preview with Playwright available in NODE_PATH.
const {chromium}=require('playwright');
const base=process.env.PREVIEW_URL || (process.argv[2] ? 'http://127.0.0.1:8096' : 'http://127.0.0.1:8098');const assert=require('assert');
(async()=>{
let server;
if(process.argv[2]){
 const http=require('node:http'),fs=require('node:fs'),path=require('node:path');
 const root=path.resolve(process.argv[2]);
 server=http.createServer((req,res)=>{
  const pathname=new URL(req.url,base).pathname;
  const file=path.resolve(root,'.'+(pathname==='/'?'/new-york/index.html':pathname));
  if(!file.startsWith(root+path.sep)||!fs.existsSync(file)||!fs.statSync(file).isFile()){res.writeHead(404);res.end();return;}
  const ext=path.extname(file);
  const mime={'.js':'text/javascript','.css':'text/css','.html':'text/html','.webp':'image/webp','.png':'image/png','.jpg':'image/jpeg','.svg':'image/svg+xml','.mp4':'video/mp4','.webm':'video/webm','.ttf':'font/ttf'}[ext]||'text/html';
  res.writeHead(200,{'Content-Type':mime});fs.createReadStream(file).pipe(res);
 });
 await new Promise(resolve=>server.listen(8096,'127.0.0.1',resolve));
}
const browser=await chromium.launch();const page=await browser.newPage({viewport:{width:390,height:844}});const events=[];const failures=[];
page.on('pageerror',e=>failures.push(e.message));
await page.route('**/token-exchange/events',async route=>{events.push(route.request().postDataJSON());await route.fulfill({status:204});});
const now=new Date().toISOString();let evidence={generated_at:now,prices:[{model:'openai/gpt-oss-120b',label:'GPT OSS 120B',provider:'tinfoil',input:'0.15825',output:'0.633'}],components:[{id:'canonical_api',name:'Canonical API',status:'up',last_checked_at:now,uptime_24h_percent:100,sample_count_24h:24,history:Array.from({length:24},()=>({bucket_start:now,sample_count:1,status:'up'}))}],attestation_check:{status:'up',last_checked_at:now},release:{platform:'gcp-confidential-space',image_digest:'sha256:'+'a'.repeat(64),source_commit:'abcdef12345'},catalogue:{models:620,providers:92}};
await page.route('**/token-exchange/evidence/**',r=>r.fulfill({json:evidence}));
let downloads=0;let success=false;
await page.route('**/token-exchange/brief',r=>{downloads++;const data=r.request().postDataJSON();assert.equal(data.resource,'brochure');assert.equal(data.website,'');return r.fulfill(success?{status:200,contentType:'application/pdf',body:'%PDF-1.4\n%%EOF'}:{status:429,body:''});});
await page.clock.install();
await page.goto(base+'/');
// Home ticker: under the header, gap-free on wide screens, one still set when motion is reduced.
for (const width of [390,1440,2560]) {
 await page.setViewportSize({width,height:900});
 const t=await page.evaluate(()=>{const set=document.querySelector('.n-ticker-set'),clip=document.querySelector('.n-ticker-clip');
  return {top:document.querySelector('.n-ticker').getBoundingClientRect().top,header:document.querySelector('header').getBoundingClientRect().bottom,
   sets:document.querySelectorAll('.n-ticker-set').length,set:set.getBoundingClientRect().width,clip:clip.getBoundingClientRect().width,
   animation:getComputedStyle(document.querySelector('.n-ticker-track')).animationName}});
 assert(Math.abs(t.top-t.header)<=1,`ticker sits under the header at ${width}px`);
 assert((t.sets-1)*t.set>=t.clip,`ticker copies fill the strip at ${width}px`);
 assert.equal(t.animation,'n-tk');
}
await page.emulateMedia({reducedMotion:'reduce'});
for (const width of [360,1280]) {
 await page.setViewportSize({width,height:800});
 assert.equal(await page.locator('.n-ticker-track').evaluate(e=>getComputedStyle(e).animationName),'none');
 assert.equal(await page.locator('.n-ticker-set:visible').count(),1);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,`still ticker fits at ${width}px`);
}
// The ticker and the daily index file. Each case loads the home page with its own series.json.
{
 // Price is the last day; the change compares it with the day seven before.
 const week=(before,last)=>[1,1,before,1,1,1,1,1,1,last];
 const file=(as_of,series)=>({as_of,unit:'USD per billion tokens',start:'2025-10-01',series});
 const madeUp={ALL:week(1000,1500),AAA:week(2000,2000),A:week(100,90),B:week(50,50.02),C:week(20,18.6)};
 // Reads the ticker on the page, or the one in the given HTML.
 const snapshot=(tp,html)=>tp.evaluate(html=>{const el=(html?new DOMParser().parseFromString(html,'text/html'):document).querySelector('.n-ticker');
  return {sets:[...el.querySelectorAll('.n-ticker-set')].map(s=>s.textContent),date:el.querySelector('time').dateTime,day:el.querySelector('time').textContent,moves:[...el.querySelectorAll('[data-change]')].map(e=>e.className)};},html||null);
 // Loads the home page with this answer for the file, and waits until ticker.js has asked for it.
 const load=async respond=>{
  const tp=await browser.newPage({viewport:{width:1440,height:900}});let asked=0;
  await tp.route('**/assets/token-index/series.json',r=>{asked++;return respond(r);});
  const request=tp.waitForRequest('**/assets/token-index/series.json');
  await tp.goto(base+'/');await request;await tp.waitForTimeout(300);
  assert.equal(asked,1,'ticker.js asks for the index file once');
  return tp;
 };
 const builtHtml=await (await page.request.get(base+'/')).text();
 const built=await snapshot(page,builtHtml);

 // A newer file: its figures show in every copy of the loop.
 let tp=await load(r=>r.fulfill({json:file('2027-01-05',madeUp)}));
 let now=await snapshot(tp);
 assert.equal(now.date,'2027-01-05');assert.equal(now.day,'Jan 5');assert.equal(now.sets.length,4);
 for (const text of now.sets) for (const part of ['$1,500 / 1B tokens +50.0% 7D','$2,000 0.0%','$90 -10.0%','$50 0.0%','$19 -7.0%']) assert(text.includes(part),`ticker copy shows ${part}`);
 assert.deepEqual(now.moves.slice(0,5),['dn up','dn flat','dn down','dn flat','dn down']);
 assert.equal(await tp.locator('.n-ticker-set').first().locator('[data-change="A"] .n-ticker-sr').textContent(),', down 10.0% over seven days');
 await tp.close();

 // The ticker keeps the figures it was built with when the file cannot be read, is no newer
 // than the build, or carries a date that is not a real day.
 for (const [why,respond] of [['unreadable',r=>r.abort()],['same day as the build',r=>r.fulfill({json:file(built.date,madeUp)})],
   ['older than the build',r=>r.fulfill({json:file('2020-01-01',madeUp)})],['bad date',r=>r.fulfill({json:file('2099-13-01',madeUp)})],
   ['one grade missing',r=>r.fulfill({json:file('2099-01-01',{...madeUp,C:[18]})})]]) {
  tp=await load(respond);assert.deepEqual(await snapshot(tp),built,`ticker keeps its built figures: ${why}`);await tp.close();
 }

 // ticker.js formats figures the way index_ticker() does: a newer file holding the build's
 // own prices and changes leaves every copy reading exactly as it was built.
 const figures=await page.evaluate(html=>{const el=new DOMParser().parseFromString(html,'text/html').querySelector('.n-ticker-set');
  return Object.fromEntries(['ALL','AAA','A','B','C'].map(code=>[code,[Number(el.querySelector(`[data-price="${code}"]`).textContent.replace(/[$,]/g,'')),parseFloat(el.querySelector(`[data-change="${code}"] [aria-hidden]`).textContent)]]));},builtHtml);
 tp=await load(r=>r.fulfill({json:file('2099-01-01',Object.fromEntries(Object.entries(figures).map(([code,[price,change]])=>[code,week(price/(1+change/100),price)])))}));
 now=await snapshot(tp);
 assert.equal(now.day,'Jan 1');assert.deepEqual(now.sets,built.sets);assert.deepEqual(now.moves,built.moves);
 await tp.close();
}
await page.emulateMedia({reducedMotion:'no-preference'});
for (const width of [1440,390]) {
 await page.setViewportSize({width,height:844});
 const heroActions=page.locator('.hero .btns, .v3-hero .btns');
 // One hero action, Start free, to TrustedRouter.
 assert.deepEqual(await heroActions.locator('a,button').allTextContents(),['Start free']);
 assert.match(await heroActions.getByRole('link',{name:'Start free',exact:true}).getAttribute('href'),/^https:\/\/trustedrouter\.com\/console\/api-keys\?/);
 assert(await page.locator('header').getByRole('link',{name:'Start building',exact:true}).isVisible());
 // The body is the hero, the Band and the press quote beside the case study; nothing else.
 assert.deepEqual(await page.locator('main > section').evaluateAll(els=>els.map(el=>el.className)),['hero-home v3-hero','v3-social']);
 assert.equal(await page.locator('#film, [data-catalog-models], .v3-labs, .v3-team-list, .closing').count(),0);
}
// The hero sentence links each report their own click name from the hero.
const heroLinks=[['Get a price for your AI spend',/^https:\/\/trustedrouter\.com\/pricing\?/,'home_pricing'],['use any model with one key',/^https:\/\/trustedrouter\.com\/console\/api-keys\?/,'home_api_key'],['privately',/^\/confidential$/,'home_confidential'],['buy batch inference priced every minute',/^\/pool$/,'home_pool'],['sell your idle compute',/^\/suppliers$/,'home_suppliers'],['Start free',/^https:\/\/trustedrouter\.com\/console\/api-keys\?/,'api_key']];
for (const [name,href,cta] of heroLinks) {
 const link=page.locator('.v3-hero').getByRole('link',{name,exact:true});
 assert.match(await link.getAttribute('href'),href);
 await link.evaluate(el=>{el.addEventListener('click',e=>e.preventDefault(),{once:true});el.click();});
}
// Start free and the hero key link open the sign-up box in place; both choices start
// TrustedRouter sign-in with the exchange tags and no next, so new accounts reach the welcome page.
const signupBox=page.locator('#m-signup');
await page.keyboard.press('Escape');await signupBox.waitFor({state:'hidden'});
for (const width of [360,1440]) {
 await page.setViewportSize({width,height:800});
 const start=page.locator('.v3-hero').getByRole('link',{name:'Start free',exact:true});
 await start.click();await signupBox.waitFor({state:'visible'});
 assert.equal(await signupBox.locator('.signup-label').innerText(),'START FREE');assert.equal(await signupBox.locator('h2').innerText(),'Sign in');
 assert((await signupBox.locator('.mbox').boundingBox()).width<=Math.min(520,width-32)+1,`sign-up box fits at ${width}px`);
 for (const [name,provider] of [['Continue with Google','google'],['Continue with GitHub','github']]) {
  const choice=signupBox.getByRole('link',{name,exact:true});
  assert.match(await choice.getAttribute('href'),new RegExp(`^https://trustedrouter\\.com/auth/${provider}/login\\?.*exchange_market=new-york`));
  assert(!(await choice.getAttribute('href')).includes('next='));assert.equal(await choice.getAttribute('target'),null);
 }
 await signupBox.getByRole('button',{name:'Close',exact:true}).click();await signupBox.waitFor({state:'hidden'});
 await start.evaluate(el=>new Promise(r=>{const t=()=>el===document.activeElement?r():requestAnimationFrame(t);t();}));
}
await page.setViewportSize({width:390,height:844});
await page.locator('.v3-hero').getByRole('link',{name:'use any model with one key',exact:true}).click();await signupBox.waitFor({state:'visible'});
await page.mouse.click(4,4);await signupBox.waitFor({state:'hidden'});
// The header Sign in opens the same box: from the bar on desktop, from the open menu on phones.
await page.setViewportSize({width:1440,height:900});await page.locator('.hdr-signin').click();await signupBox.waitFor({state:'visible'});
assert.equal(await signupBox.locator('.signup-label').innerText(),'START FREE');assert.equal(await signupBox.locator('h2').innerText(),'Sign in');await page.keyboard.press('Escape');await signupBox.waitFor({state:'hidden'});
await page.setViewportSize({width:390,height:844});await page.getByRole('button',{name:'Menu',exact:true}).click();await page.locator('.hdr-signin').click();await signupBox.waitFor({state:'visible'});
assert.equal(await page.locator('#menuBtn').getAttribute('aria-expanded'),'false');await page.keyboard.press('Escape');await signupBox.waitFor({state:'hidden'});
await page.waitForFunction(()=>document.activeElement.id==='menuBtn');
await page.waitForTimeout(200);
for (const [,,cta] of heroLinks) assert(events.some(e=>e.event==='nyte.cta_clicked'&&e.cta===cta&&e.position==='hero'),cta);
await page.getByRole('button',{name:'Menu',exact:true}).click();
await page.keyboard.press('Tab');assert.equal(await page.evaluate(()=>document.activeElement.getAttribute('href')),'/confidential');
await page.keyboard.press('Escape');assert.equal(await page.evaluate(()=>document.activeElement.id),'menuBtn');
assert.equal(await page.locator('#menuBtn').getAttribute('aria-expanded'),'false');

await page.clock.resume();
await page.getByRole('button',{name:'Menu',exact:true}).click();await page.locator('#nav').getByRole('link',{name:'Confidential API',exact:true}).click();await page.waitForURL('**/confidential');
await page.locator('.privacy-price').first().waitFor();assert.equal(await page.locator('[data-live-price-unit],[data-live-checked]').count(),0);for(const name of ['Published release','Live status']){const l=page.getByRole('link',{name,includeHidden:true});assert.equal(await l.count(),1);assert(!(await l.isVisible()),`${name} hides once data shows`);}assert.equal(await page.locator('.tbl-foot').count(),0);assert.equal(await page.locator('.health-bar').count(),0);assert.equal(await page.locator('.uptime-figure').count(),1);assert.equal(await page.locator('.uptime-figure').textContent(),'100.00%');assert.equal(await page.locator('.build-digest').count(),1);{const t=page.locator('.digest-toggle');assert.equal(await t.getAttribute('aria-expanded'),'false');assert.match(await t.textContent(),/^sha256:[a-f0-9]{8}…[a-f0-9]{6}$/);await t.click();assert.equal(await t.getAttribute('aria-expanded'),'true');assert.match(await t.textContent(),/^sha256:[a-f0-9]{64}$/);await t.click();assert.equal(await t.getAttribute('aria-expanded'),'false');}assert.equal(await page.locator('.att-unproven dd').textContent(),'Not proven by attestation');assert.equal(await page.locator('.privacy-provider').first().textContent(),'Verified + E2EE');assert.equal(await page.locator('.privacy-host').first().textContent(),'Tinfoil');
assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
// One action in the hero: Get your API key, to TrustedRouter's API keys page.
assert.deepEqual(await page.locator('.hero-api .btn').allTextContents(),['Get your API key']);assert.match(await page.locator('.hero-api .btn').getAttribute('href'),/^https:\/\/trustedrouter\.com\/console\/api-keys\?/);
await page.locator('.hero-api .btn').click();await signupBox.waitFor({state:'visible'});assert.equal(await signupBox.locator('h2').innerText(),'Get your API key');
assert.equal(await signupBox.locator('.signup-label').innerText(),'START FREE');assert.equal(page.url().endsWith('/confidential'),true);await page.keyboard.press('Escape');await signupBox.waitFor({state:'hidden'});
await page.locator('header .btn-sm',{hasText:'Start building'}).click();await page.waitForURL('**/confidential#start');
// The page body has no deck button; the menu's Buyer deck link opens the form in place.
await page.getByRole('button',{name:'Menu',exact:true}).click();await page.locator('#nav a[href="/#deck"]').click();await page.locator('#m-deck').waitFor({state:'visible'});
await page.getByRole('button',{name:'Download the deck',exact:true}).click();assert.equal(downloads,0);
await page.locator('input[name=email]').fill('preview@example.com');await page.getByRole('button',{name:'Download the deck',exact:true}).click();await page.waitForFunction(()=>document.getElementById('brochure-status').dataset.state==='error');assert.equal(downloads,1);assert(!(events.some(e=>e.event==='nyte.form_submitted')));
success=true;const download=page.waitForEvent('download');await page.getByRole('button',{name:'Download the deck',exact:true}).click();assert.equal((await download).suggestedFilename(),'NYTE-Buyer-Deck.pdf');await page.waitForFunction(()=>document.getElementById('brochure-status').dataset.state==='success');
await page.keyboard.press('Escape');assert(!(await page.locator('#m-deck').isVisible()));
await page.waitForTimeout(200);assert(events.some(e=>e.event==='nyte.form_submitted'&&e.form==='buyer_deck'));assert(events.some(e=>e.event==='nyte.cta_clicked'&&e.cta==='api_quick_start'));assert(events.every(e=>!('email' in e)));
evidence={...evidence,generated_at:'2000-01-01T00:00:00Z'};await page.reload();for(const name of ['Published release','Live status'])await page.getByRole('link',{name}).waitFor({state:'visible'});assert.equal(await page.locator('.build-digest').count(),0);assert.equal(await page.locator('.uptime-figure').count(),0);

await page.setViewportSize({width:1440,height:900});
await page.goto(base+'/index');
await page.getByRole('link',{name:'Start building',exact:true}).click();await page.waitForURL('**/confidential#start');assert.equal(await page.locator('#start').count(),1);
await page.goto(base+'/index');
await page.getByRole('link',{name:'Explore the open-source inference stack',exact:true}).click();await page.waitForURL('**/suppliers#open-stack');assert.equal(await page.locator('#open-stack').count(),1);
// New York's pages list no other markets.
for (const path of ['/', '/confidential', '/suppliers', '/providers', '/trusted-cowork', '/buy', '/neocloud-accelerator', '/index', '/media-kit']) {
 await page.goto(base+path);
 assert.equal(await page.locator('.market-links, nav[aria-label="Exchange markets"], .footer-markets').count(),0,`${path} lists no other markets`);
 const others=await page.locator('a[href]').evaluateAll(links=>links.map(a=>new URL(a.href).hostname).filter(h=>/tokenexchange\.com$|token\.exchange$/.test(h)&&h!=='nytokenexchange.com'&&!h.endsWith('.nytokenexchange.com')));
 assert.deepEqual(others,[],`${path} links no other exchange`);
}
// Narrow-phone buttons keep their approved labels inside their touch targets.
for (const path of ['/', '/confidential', '/suppliers', '/providers', '/trusted-cowork', '/buy', '/neocloud-accelerator']) {
 await page.setViewportSize({width:320,height:844});
 await page.goto(base+path);await page.evaluate(()=>document.fonts.ready);
 const overflowing=await page.locator('.btns .btn').evaluateAll(elements=>elements
  .filter(el=>el.getClientRects().length && el.scrollWidth>el.clientWidth+1)
  .map(el=>el.textContent.trim()));
 assert.deepEqual(overflowing,[],`${path}: button text must fit at 320px`);
}
// The shared mobile header retains its primary CTA, and the API hero ends close under its button.
for (const width of [320, 360, 390, 430, 768, 880]) {
 await page.setViewportSize({width,height:844});await page.goto(base+'/confidential');await page.evaluate(()=>document.fonts.ready);
 const cta=page.locator('header .btn-sm');assert(await cta.isVisible());
 assert.equal(await cta.getAttribute('href'),'/confidential#start');
 const layout=await page.evaluate(()=>{
  const header=document.querySelector('.hdr'),hero=document.querySelector('.hero-api');
  return {overflow:document.documentElement.scrollWidth>innerWidth || header.scrollWidth>header.clientWidth,
   brandGap:document.querySelector('.hdr>.btn-sm').getBoundingClientRect().left-header.querySelector('.brand').getBoundingClientRect().right,
   gap:hero.getBoundingClientRect().bottom-hero.querySelector('.btns').getBoundingClientRect().bottom};
 });
 assert(!layout.overflow,`header must fit at ${width}px`);
 if(width<=600)assert(layout.brandGap>=24,`wordmark needs breathing room at ${width}px`);
 // The hero follows its content; its Band sits at the foot of the page, above the footer.
 assert(layout.gap<=81,`API hero must follow its content at ${width}px`);
 assert.equal(await page.locator('.hero-api+.v3-band').count(),0);assert.equal(await page.locator('.cf-faq+.v3-band').count(),1);
}
// Published index dates and movements remain readable on phones and desktop.
for (const width of [320,390,768,1440]) {
 await page.setViewportSize({width,height:900});await page.goto(base+'/suppliers');await page.evaluate(()=>document.fonts.ready);
 const card=page.locator('.idx');
 const iso=await card.locator('time').getAttribute('datetime');
 assert.equal(await card.locator('time').textContent(),`${iso.slice(5,7)}/${iso.slice(8,10)}/${iso.slice(2,4)}`);
 assert.equal(await card.locator('.idx-change').count(),5);
 assert(await card.locator('.idx-change').evaluateAll(elements=>elements.every(el=>{
  const r=el.getBoundingClientRect();return r.width>0 && el.scrollWidth<=el.clientWidth && r.right<=innerWidth;
 })),`index changes must fit at ${width}px`);
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 await page.goto(base+'/');await page.evaluate(()=>document.fonts.ready);
 assert(await page.locator('.stat .v').evaluateAll(elements=>elements.every(el=>el.scrollWidth<=el.clientWidth)),`stats must fit at ${width}px`);
}

// Keep both downloads in the first screen, including short phones.
// Brand v3 puts the screenshot inside the hero, 40px under the downloads (the approved phone layout).
for (const [width,height] of [[320,568],[390,667],[390,844]]) {
 await page.setViewportSize({width,height});await page.goto(base+'/trusted-cowork');await page.evaluate(()=>document.fonts.ready);
 const layout=await page.evaluate(()=>({bottom:document.querySelector('.cw-hero .btn-secondary').getBoundingClientRect().bottom,image:document.querySelector('.cw-screenshot').getBoundingClientRect().top,v3:!!document.querySelector('.cw-hero .cw-screenshot')}));
 assert(layout.bottom<=height-24,`downloads must fit ${width}x${height}`);
 assert(layout.image<=height-80 && (layout.v3 || layout.image>=height-140),'recognizable screenshot preview fits in the first screen');
 assert.equal(layout.image-layout.bottom,layout.v3?40:32,'space separates the screenshot from the CTAs');
 assert.equal(await page.locator('.cw-meta').count(),0);
 const top=await page.locator('.cw-hero h1').evaluate(el=>el.getBoundingClientRect().top+scrollY);
 await page.setViewportSize({width,height:height+80});
 await page.evaluate(()=>scrollTo(0,120));
 assert.equal(await page.locator('.cw-hero h1').evaluate(el=>el.getBoundingClientRect().top+scrollY),top);
}
// Compare each shell's menu with the homepage; Python checks it against the registry.
await page.goto(base+'/');
const expectedNavigation=await page.locator('#nav .nav-panel a').evaluateAll(items=>items.map(item=>({
 href:item.getAttribute('href').split('?')[0],group:item.closest('.nav-group').dataset.group,
 label:item.querySelector('.nav-label').textContent
})));
const shellRoutes=['/',...expectedNavigation.map(item=>item.href).filter(href=>href.startsWith('/')&&!href.includes('#')),'/reserved-tokens-terms'];
// Every shell page uses the same two menus across the collapse boundary (900px, kit Nav).
for (const path of shellRoutes) {
 for (const width of [390,768,900,901,1024,1440]) {
  await page.setViewportSize({width,height:900});await page.goto(base+path);await page.evaluate(()=>document.fonts.ready);
  assert.equal(await page.locator('#menuBtn').isVisible(),width<=900);
  if(width<=900){
   await page.locator('#menuBtn').click();
   // Phone menu: one list of three groups, every link showing; Sign in moves into the bar.
   assert.deepEqual(await page.locator('#nav .nav-heading').allTextContents(),['Products','Market','Resources']);
   for(const item of await page.locator('#nav a').all())assert(await item.isVisible());
   assert(await page.locator('.hdr-signin').isVisible());
   await page.locator('#menuBtn').click();
  }else{
   for(const group of ['buy','exchange']){
    await page.locator(`[data-group=${group}] .nav-toggle`).click();
    for(const item of await page.locator(`#nav-${group} a`).all())assert(await item.isVisible());
    await page.locator(`[data-group=${group}] .nav-toggle`).click();
   }
  }
  assert.deepEqual(await page.locator('#nav .nav-panel a').evaluateAll(items=>items.map(item=>({
   href:item.getAttribute('href').split('?')[0],group:item.closest('.nav-group').dataset.group,
   label:item.querySelector('.nav-label').textContent
  }))),expectedNavigation);
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 }
}
// Shared interaction behavior is exercised once per desktop width, not on every route.
await page.goto(base+'/');
for(const width of [901,1024,1440]){
 await page.setViewportSize({width,height:900});
 for(const group of ['buy','exchange']){
  const button=page.locator(`[data-group=${group}] .nav-toggle`);
  await button.focus();await page.keyboard.press('Enter');
  assert.equal(await button.getAttribute('aria-expanded'),'true');
  assert(await page.locator(`#nav-${group}`).isVisible());
  assert.equal(await page.locator('.nav-group.open').count(),1);
  await page.keyboard.press('Escape');
  assert(!(await page.locator(`#nav-${group}`).isVisible()));
  assert.equal(await button.getAttribute('aria-expanded'),'false');
  // Menus open on click only (kit NavMenu), and a click outside closes them.
  await page.locator(`[data-group=${group}]`).hover();
  assert(!(await page.locator(`#nav-${group}`).isVisible()));
  await button.click();
  assert(await page.locator(`#nav-${group}`).isVisible());
  // The full-width panel covers the top of the page, so click below it.
  await page.mouse.click(4,860);
  assert(!(await page.locator(`#nav-${group}`).isVisible()));
 }
}
await page.goto(base+'/trusted-cowork');
assert.equal(await page.locator('#nav a[href="/trusted-cowork"]').getAttribute('aria-current'),'page');
assert.match(await page.locator('[data-group=buy] .nav-toggle').getAttribute('class'),/on/);
await page.setViewportSize({width:390,height:844});
assert(await page.locator('.cw-screenshot img').evaluate(el=>el.complete&&el.naturalWidth===1360&&el.naturalHeight===234));
await page.keyboard.press('Tab');
await page.locator('.cw-hero a').first().focus();
assert.equal(await page.locator('.cw-hero a').first().evaluate(el=>getComputedStyle(el).outlineStyle),'solid');
await page.locator('.cw-hero a').first().evaluate(el=>el.addEventListener('click',e=>e.preventDefault()));
await page.locator('.cw-hero a').first().click();
// Poll for the beacon instead of a fixed wait: CI runners can take longer than 100ms to deliver it.
const sawEvent=async match=>{for(let i=0;i<100&&!events.some(match);i++) await page.waitForTimeout(50);return events.some(match);};
assert(await sawEvent(e=>e.event==='nyte.cta_clicked'&&e.cta==='download_apple_silicon'&&e.page==='/trusted-cowork'&&e.position==='hero'));
for (const [selector,cta] of [['.btn-primary','download_apple_silicon'],['.btn-secondary','download_intel_mac']]) {
 const button=page.locator('.cw-download '+selector);
 await button.evaluate(el=>el.addEventListener('click',e=>e.preventDefault()));
 await button.click();
 assert(await sawEvent(e=>e.event==='nyte.cta_clicked'&&e.cta===cta&&e.page==='/trusted-cowork'&&e.position==='close'));
}
// Date behavior uses independent sample links and a fixed clock, not the page roster.
await page.clock.install({time:new Date('2026-10-27T12:00:00')});
let sampleDates=['2026-10-14','2026-10-15','2026-10-13','2026-10-28',null];
await page.route(base+'/',async route=>{
 const response=await route.fetch();
 const items=sampleDates.map((date,i)=>`<a href="/sample-${i}" ${date?`data-added="${date}"`:''}>Sample ${i}<span class="tag cc" hidden>NEW</span></a>`).join('');
 const body=(await response.text()).replace(/(<nav class="nav"[^>]*>)[\s\S]*?<\/nav>/,`$1${items}</nav>`);
 await route.fulfill({response,body});
});
const visibleChips=()=>page.locator('#nav a:has(.tag:not([hidden]))').evaluateAll(items=>items.map(item=>item.getAttribute('href')));
await page.goto(base+'/');
assert.deepEqual(await visibleChips(),['/sample-0','/sample-1']);
await page.clock.fastForward(24*60*60*1000);
assert.deepEqual(await visibleChips(),['/sample-1','/sample-3']);
await page.clock.fastForward(24*60*60*1000);
assert.deepEqual(await visibleChips(),['/sample-3']);
sampleDates=['2026-10-28','2026-10-26','2026-10-29','2026-10-27'];
await page.reload();
assert.deepEqual(await visibleChips(),['/sample-0','/sample-2','/sample-3']);
// Same-day additions have a stable cap, independent of the real page roster.
sampleDates=Array(4).fill('2026-10-29');
await page.reload();
assert.deepEqual(await visibleChips(),['/sample-0','/sample-1','/sample-2']);
// A tab returning after sleep must expire chips without waiting for a timer.
await page.clock.setSystemTime(new Date('2026-11-12T12:00:00'));
await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
assert.deepEqual(await visibleChips(),[]);
// Builds without Git omit dates, so every chip stays hidden.
sampleDates=Array(4).fill(null);
await page.reload();
assert.deepEqual(await visibleChips(),[]);
await page.clock.resume();await page.unroute(base+'/');
// Both direct and same-page deck links open the existing dialog.
await page.goto(base+'/#deck');await page.locator('#m-deck').waitFor({state:'visible'});
await page.keyboard.press('Escape');await page.goto(base+'/');
await page.setViewportSize({width:1440,height:900});
const exchange=page.locator('[data-group=exchange] .nav-toggle');
await exchange.click();await page.locator('#nav a[href="/#deck"]').click();
await page.locator('#m-deck').waitFor({state:'visible'});await page.keyboard.press('Escape');await page.locator('#m-deck').waitFor({state:'hidden'});
// The menu link opens the form in place: no navigation, no hash, and it reopens on a second click.
assert.equal(new URL(page.url()).hash,'');
await exchange.click();await page.locator('#nav a[href="/#deck"]').click();
await page.locator('#m-deck').waitFor({state:'visible'});
await page.keyboard.press('Escape');await page.locator('#m-deck').waitFor({state:'hidden'});
// Every page carries the buyer deck form: the menu opens it over that page, and #deck opens it on load.
for(const route of ['/suppliers','/confidential','/buy']){
 await page.goto(base+route);
 await exchange.click();await page.locator('#nav a[href="/#deck"]').click();
 await page.locator('#m-deck').waitFor({state:'visible'});
 assert.equal(new URL(page.url()).pathname,route,`menu Buyer deck stays on ${route}`);
 assert.equal(await page.locator('#m-deck #brochure-form').count(),1);
 await page.keyboard.press('Escape');await page.locator('#m-deck').waitFor({state:'hidden'});
 await page.goto(base+route+'#deck');await page.locator('#m-deck').waitFor({state:'visible'});
 await page.keyboard.press('Escape');await page.locator('#m-deck').waitFor({state:'hidden'});
}
await page.goto(base+'/');
// Escape from a panel item returns focus without reopening the panel.
await page.locator('[data-group=buy] .nav-toggle').click();await page.locator('#nav a[href="/confidential"]').focus();
await page.keyboard.press('Escape');assert(!(await page.locator('#nav-buy').isVisible()));
const buyToggle=page.locator('[data-group=buy] .nav-toggle');
await buyToggle.click();assert(await page.locator('#nav-buy').isVisible());
await buyToggle.click();assert(!(await page.locator('#nav-buy').isVisible()));
if(process.env.NYTE_NAV_SHOTS){
 const fs=require('node:fs');fs.mkdirSync(process.env.NYTE_NAV_SHOTS,{recursive:true});
 for(const width of [390,768,1024,1440]){
  await page.setViewportSize({width,height:1000});await page.goto(base+'/');await page.evaluate(()=>document.fonts.ready);
  if(width<=900)await page.locator('#menuBtn').click();else await page.locator('[data-group=buy] .nav-toggle').click();
  await page.screenshot({path:`${process.env.NYTE_NAV_SHOTS}/nav-${width}.png`});
 }
}
// Cities on this design: their own home page, and New York's shared pages under the city's name.
if(process.argv[2]){
 const fs=require('node:fs'),path=require('node:path');const root=path.resolve(process.argv[2]);
 const markets=JSON.parse(fs.readFileSync(path.join(__dirname,'markets.json')));
 const cities=JSON.parse(fs.readFileSync(path.join(__dirname,'nyte-cities.json')));
 for(const slug of Object.keys(cities)){
  const market={...markets.find(m=>m.slug===slug),...cities[slug]};
  const city=await browser.newContext();
  await city.route(`https://${market.domain}/**`,r=>{const p=new URL(r.request().url()).pathname;const file=path.join(root,p==='/'?`${slug}/index.html`:p);
   if(!file.startsWith(root+path.sep)||!fs.existsSync(file)||!fs.statSync(file).isFile())return r.fulfill({status:404,body:''});
   return r.fulfill({path:file,contentType:file.endsWith('.css')?'text/css':file.endsWith('.js')?'text/javascript':path.extname(file)?undefined:'text/html'});});
  await city.route(url=>!url.hostname.endsWith(market.domain),r=>r.abort());
  const cityPage=await city.newPage();cityPage.on('pageerror',e=>failures.push(`${slug}: ${e.message}`));
  for(const width of [390,1280]){
   await cityPage.setViewportSize({width,height:900});
   await cityPage.goto(`https://${market.domain}/`);
   assert.equal(await cityPage.locator('.hdr .brand-place').innerText(),market.logo_place||market.region);
   assert.equal(await cityPage.locator('.brand-by').count(),0,'the city home never names NYTE');
   assert.equal(await cityPage.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,`${slug} home fits at ${width}px`);
   // Keyboard focus reveals even the partly clipped final market link.
   await cityPage.evaluate(()=>document.fonts.ready);
   await cityPage.locator('.market-links a').first().focus();
   const links=await cityPage.locator('.market-links a').count();
   for (let index=1;index<links;index++) await cityPage.keyboard.press('Tab');
   const focused=await cityPage.locator('.market-links').evaluate(nav=>{
    const link=document.activeElement, box=link.getBoundingClientRect(), rail=nav.getBoundingClientRect();
    return {last:link===nav.lastElementChild,visible:box.left>=rail.left-1 && box.right<=rail.right+1};
   });
   assert(focused.last && focused.visible,`${slug} footer market focus must be visible at ${width}px`);
   await cityPage.goto(`https://${market.domain}/suppliers`);
   assert.equal(await cityPage.locator('.hdr .brand-place').innerText(),market.logo_place||market.region);
   assert.equal(await cityPage.locator('.brand-by').count(),0,'pages outside checkout keep the city name alone');
   await cityPage.goto(`https://${market.domain}/confidential`);
   assert.equal(await cityPage.evaluate(()=>document.body.dataset.market),slug,`${slug} analytics market`);
   const signup=new URL(await cityPage.locator('a[href^="https://trustedrouter.com/"][href*="exchange_market="]').first().getAttribute('href'));
   assert.equal(signup.searchParams.get('exchange_market'),slug);assert.equal(signup.searchParams.get('utm_source'),market.domain);
   const place=market.faq_place??market.region;
   assert.equal(await cityPage.locator('#place-faq').count(),place?1:0,`${slug} data-location FAQ`);
   if(place)assert.equal(await cityPage.locator('#place-faq summary').textContent(),`Do requests run in ${place}?`);
   await cityPage.goto(`https://${market.domain}/buy`);
   assert.equal(await cityPage.locator('.hdr .brand-place').innerText(),market.logo_place||market.region);
   assert.equal(await cityPage.locator('.hdr .brand-by').innerText(),'by NYTE');
   assert.equal(await cityPage.locator('.buy-intro a, a[href*="manage-reservation"]').first().getAttribute('href'),'https://nytokenexchange.com/manage-reservation');
   assert.equal(await cityPage.evaluate(()=>document.documentElement.dataset.billedBy),'New York Token Exchange (NYTE)','city checkout names who bills the card');
   assert.equal(await cityPage.title(),`Reserved tokens | ${market.name} · by NYTE`);
   assert.equal(await cityPage.locator('[data-exchange-name]').textContent(),`${market.name} · by NYTE`);
   assert.equal(await cityPage.locator('.market-links').count(),0,'shared pages list no other markets');
   assert.equal(await cityPage.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false,`${slug} /buy fits at ${width}px`);
  }
  await city.close();
 }
}
const noJs=await browser.newContext({javaScriptEnabled:false,viewport:{width:1100,height:900}});
const noJsPage=await noJs.newPage();
await noJsPage.goto(base+'/trusted-cowork');
assert.equal(await noJsPage.locator('#menuBtn').isVisible(),false);
for(const group of ['buy','exchange']){
 await noJsPage.locator(`[data-group=${group}] .nav-toggle`).focus();
 assert(await noJsPage.locator(`#nav-${group}`).isVisible());
}
await noJsPage.setViewportSize({width:390,height:844});
for(const link of await noJsPage.locator('#nav a').all())assert(await link.isVisible(),'no-JS phone navigation stays available');
await noJs.close();
assert.deepEqual(failures,[]);console.log('PASS: mobile navigation, quick start, valid live evidence, stale fallback, PDF success/error, analytics, no PII');await browser.close();if(server)await new Promise(resolve=>server.close(resolve));
})().catch(error=>{console.error(error);process.exit(1);});
