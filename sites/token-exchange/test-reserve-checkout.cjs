/* Run the shipped UI with the same rendered-control fixture as the facility tests. */
const assert = require('node:assert/strict');
// CI supplies its rendered page; direct `node --test` builds the same fixture.
if (!process.argv[2]) {
  const fs = require('node:fs');
  const path = require('node:path');
  const root = fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'nyte-checkout-'));
  process.on('exit', () => fs.rmSync(root, {recursive:true, force:true}));
  require('node:child_process').execFileSync('python3', [path.join(__dirname, 'build.py'), '--output', root]);
  process.argv[2] = path.join(root, 'buy');
}
const {setup} = require('./test-buy-facilities.cjs');
const quoteFor = (s, url, discount=1000) => {
  const grade=s.radio('grade', new URL(url).searchParams.get('grade'));
  const lots=Number(new URL(url).searchParams.get('lots'));
  const listCents=Number(grade.dataset.price)*100;
  const perLot=Math.floor((listCents*(10000-discount)+5000)/10000);
  const subtotal=perLot*lots;
  const exchangeFee=Math.floor((subtotal*10+5000)/10000);
  const processingFee=Math.ceil((subtotal+exchangeFee+30)*10000/9710)-subtotal-exchangeFee;
  return {grade:grade.value,lots,index_as_of:s.get('as-of').dateTime,
    list_price_cents:listCents,per_lot_cents:perLot,discount_bps:discount,max_lots:100,
    subtotal_cents:subtotal,exchange_fee_bps:10,exchange_fee_cents:exchangeFee,
    processing_fee_bps:290,processing_fee_fixed_cents:30,processing_fee_cents:processingFee,
    total_cents:subtotal+exchangeFee+processingFee};
};
const flush = async (s, longest=Infinity) => {
  for (const [id, fn] of [...s.timers].filter(([, fn]) => fn.delay <= longest)) { s.timers.delete(id); fn(); }
  await new Promise(setImmediate);
};
(async () => {
  const requests=[];
  const s=setup('?step=2&unit=blocks&grade=C', {fetch: async (url, options) => {
    requests.push({url,options});
    if (url.includes('/quote?')) {
      return {ok:true,json:async()=>quoteFor(s,url)};
    }
    return {ok:true,json:async()=>({url:'https://checkout.stripe.com/c/pay/reserved'})};
  }});
  s.radio('grade','C').dataset.price='27';
  assert.equal(s.get('reserve').hidden,false);
  assert.equal(s.get('reserve-button').disabled,true);
  await flush(s);
  const expectedCents=Math.floor((Number(s.radio('grade','C').dataset.price)*100*9000+5000)/10000);
  assert(s.get('reserve-price').textContent.includes(new Intl.NumberFormat('en-US',{style:'currency',currency:'USD'}).format(expectedCents/100)));
  assert.equal(s.get('reserve-price').textContent, '$24.30 per lot · 10% early-reservation discount · 1 lot: $24.30 + $0.02 NYTE exchange fee (0.1%) + $1.04 card processing fee = $25.36 USD total. Index as of ' + s.get('as-of').dateTime + '. Up to 100 lots by card; larger orders by call.');
  assert.equal(s.get('reserve-button').disabled,true,'terms required even with quote');
  await s.get('reserve-button').click();
  assert(!requests.some(r=>r.url.endsWith('/checkout')));
  s.get('reserve-terms').checked=true;s.handlers.change();
  assert.equal(s.get('reserve-button').disabled,false);
  await s.get('reserve-button').click();
  const post=requests.find(r=>r.url.endsWith('/checkout'));
  assert.deepEqual(JSON.parse(post.options.body),{grade:'C',lots:1,terms_accepted:true});
  assert.equal(post.options.credentials,'omit');
  assert.equal(s.location.redirect,'https://checkout.stripe.com/c/pay/reserved');
  assert.equal(s.events.filter(e=>e.event==='nyte.reserve_checkout_started').length,1);
  for (const [name,value] of [['unit','throughput'],['unit','unsure'],['underlying','model'],['underlying','facility']]) {
    s.change(name,value);
    assert.equal(s.get('reserve').hidden,true);
    assert.equal(s.get('reserve-button').disabled,true);
  }
  for (const field of ['per_lot_cents','subtotal_cents','exchange_fee_bps','exchange_fee_cents',
                       'processing_fee_bps','processing_fee_fixed_cents','processing_fee_cents','total_cents']) {
    for (const missing of [false,true]) {
      const bad=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>({ok:true,json:async()=>{
        const quote=quoteFor(bad,url);
        if (missing) delete quote[field]; else quote[field] += 1;
        return quote;
      }})});
      bad.get('reserve-terms').checked=true;
      await flush(bad);
      assert.equal(bad.get('reserve-button').disabled,true, `${field} ${missing ? 'missing' : 'mismatch'}`);
      assert(bad.get('reserve-price').textContent.includes('Quote unavailable'),field);
    }
  }
  for (const [indexPrice, expectedTotal] of [['0.01',32], ['2000000',185561308]]) {
    const outOfRange=setup('?step=2&unit=blocks&grade=C', {fetch:async url=>({ok:true,json:async()=>{
      // All fields agree with the displayed index and published fee rates.
      const quote=quoteFor(outOfRange,url);
      assert.equal(quote.total_cents,expectedTotal);
      return quote;
    }})});
    outOfRange.radio('grade','C').dataset.price=indexPrice;
    outOfRange.get('reserve-terms').checked=true;
    await flush(outOfRange);
    assert.equal(outOfRange.get('reserve-button').disabled,true, `charge bound: ${expectedTotal}`);
    assert(outOfRange.get('reserve-price').textContent.includes('Quote unavailable'));
  }
  const multi=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>({ok:true,json:async()=>quoteFor(multi,url)})});
  multi.radio('grade','A').dataset.price='863';
  multi.input('3');
  multi.get('reserve-terms').checked=true;
  await flush(multi);
  assert.equal(multi.get('reserve-button').disabled,false);
  assert(multi.get('reserve-price').textContent.includes('3 lots: $2,330.10 + $2.33 NYTE exchange fee (0.1%) + $69.97 card processing fee = $2,402.40 USD total.'));
  const returned=setup('?reserved=success&email=private&grade=AAA&lots=999&session_id=private');
  assert.equal(returned.get('reserved-success').hidden,false);
  assert.deepEqual(returned.events.find(e=>e.event==='nyte.reserve_checkout_succeeded'),{event:'nyte.reserve_checkout_succeeded'});
  const failure=setup('?step=2', {fetch:async()=>({ok:false})});
  await flush(failure);
  assert.equal(failure.get('reserve-button').disabled,true);
  assert(failure.get('reserve-price').textContent.includes('Book a call'));
  // The server's index moved on after this page was built: show its day and prices, then sell.
  const grades=['AAA','A','B','C'];
  const listed={AAA:1234500,A:67800,B:9100,C:2300};
  const newer=(state,url,change={})=>{
    const query=new URL(url).searchParams, grade=query.get('grade'), lots=Number(query.get('lots'));
    const perLot=Math.floor((listed[grade]*9000+5000)/10000),subtotal=perLot*lots;
    const exchangeFee=Math.floor((subtotal*10+5000)/10000);
    const processingFee=Math.ceil((subtotal+exchangeFee+30)*10000/9710)-subtotal-exchangeFee;
    return {...quoteFor(state,url),index_as_of:'2031-03-01',list_price_cents:listed[grade],per_lot_cents:perLot,
      subtotal_cents:subtotal,exchange_fee_cents:exchangeFee,processing_fee_cents:processingFee,
      total_cents:subtotal+exchangeFee+processingFee,...change[grade]};
  };
  const settle=async state=>{await flush(state);await new Promise(setImmediate);await new Promise(setImmediate);};
  const moved=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>({ok:true,json:async()=>url.includes('/quote?')
    ? newer(moved,url) : {url:'https://checkout.stripe.com/c/pay/moved'}})});
  moved.input('2');
  await settle(moved);
  assert.equal(moved.get('as-of').dateTime,'2031-03-01');
  assert.equal(moved.get('as-of').textContent,'March 1, 2031');
  for (const [grade,price,label] of [['AAA','12345','$12,345'],['A','678','$678'],['B','91','$91'],['C','23','$23']]) {
    assert.equal(moved.radio('grade',grade).dataset.price,price);
    assert.equal(moved.get(`price-${grade}`).textContent,label);
  }
  assert(moved.get('total').textContent.includes('$1,356 USD'));
  assert(moved.get('total').textContent.includes('As of March 1, 2031'));
  assert(moved.get('reserve-price').textContent.startsWith('$610.20 per lot'));
  assert(moved.get('reserve-price').textContent.includes('Index as of 2031-03-01'));
  assert.equal(moved.get('reserve-button').disabled,true,'terms still required');
  moved.get('reserve-terms').checked=true;moved.handlers.change();
  await moved.get('reserve-button').click();
  assert.equal(moved.location.redirect,'https://checkout.stripe.com/c/pay/moved');
  // A price with cents reads the same in the label and the total.
  const withCents=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>({ok:true,json:async()=>{
    const saved=listed.A;listed.A=67855;
    try { return newer(withCents,url); } finally { listed.A=saved; }
  }})});
  await settle(withCents);
  assert.equal(withCents.get('price-A').textContent,'$678.55');
  assert(withCents.get('total').textContent.includes('$678.55 USD'));
  // A cached page without the price labels changes nothing and sells nothing.
  const cached=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>({ok:true,json:async()=>newer(cached,url)})});
  const builtPrices=grades.map(grade=>cached.radio('grade',grade).dataset.price);
  cached.nodes.delete('buy-price-C');
  cached.get('reserve-terms').checked=true;
  await settle(cached);
  assert.deepEqual(grades.map(grade=>cached.radio('grade',grade).dataset.price),builtPrices);
  assert.equal(cached.get('reserve-button').disabled,true);
  assert(cached.get('reserve-price').textContent.includes('Reload'));
  // An answer to an earlier visit to the same choice cannot replace the newer one, nor turn it off.
  for (const late of ['older day','failure']) {
    const held=[];
    const again=setup('?step=2&unit=blocks&grade=A', {fetch:url=>new Promise(resolve=>held.push({url,resolve}))});
    const answer=(request,day)=>request.resolve({ok:day!==null,json:async()=>{
      const grade=new URL(request.url).searchParams.get('grade');
      return newer(again,request.url,{[grade]:{index_as_of:day}});
    }});
    await flush(again); // The first A quote waits.
    answer(held.shift(),'2031-02-27');
    await settle(again);
    const old=held.splice(0);
    assert.equal(old.length,4);
    again.change('grade','B');again.change('grade','A');
    await flush(again);
    answer(held.shift(),'2031-03-01');
    await settle(again);
    held.splice(0).forEach(request=>answer(request,'2031-03-01'));
    await settle(again);
    again.get('reserve-terms').checked=true;again.handlers.change();
    assert.equal(again.get('reserve-button').disabled,false,late);
    const settled=again.get('reserve-price').textContent;
    old.forEach(request=>answer(request,late==='failure'?null:'2031-02-27'));
    await settle(again);
    assert.equal(again.get('as-of').dateTime,'2031-03-01',late);
    assert.equal(again.get('reserve-price').textContent,settled,late);
    assert.equal(again.get('reserve-button').disabled,false,late);
  }
  // Changing the choice while the four prices load asks for them once.
  const waiting=[];let asked=0;
  const busy=setup('?step=2&unit=blocks&grade=A', {fetch:url=>{
    asked+=1;
    const answer={ok:true,json:async()=>newer(busy,url)};
    return new URL(url).searchParams.get('lots')==='1'&&asked>1 ? new Promise(resolve=>waiting.push(()=>resolve(answer))) : Promise.resolve(answer);
  }});
  await settle(busy);
  for (let lots=2;lots<=31;lots+=1) { busy.input(String(lots));await settle(busy); }
  assert.equal(asked,31+4);
  waiting.forEach(release=>release());
  await settle(busy);
  assert(busy.get('reserve-price').textContent.includes('31 lots'));
  // A release can answer from two days in turn: each day's four prices are asked for once,
  // while they load and after.
  for (const slow of [true,false]) {
    let turn=0,count=0;const slowAnswers=[];
    const rolling=setup('?step=2&unit=blocks&grade=A', {fetch:url=>{
      count+=1;
      const query=new URL(url).searchParams, single=query.get('lots')==='1';
      const day=single ? (turn%2 ? '2031-03-01' : '2031-02-28') : (++turn%2 ? '2031-03-01' : '2031-02-28');
      const answer={ok:true,json:async()=>newer(rolling,url,{[query.get('grade')]:{index_as_of:day}})};
      return single&&slow ? new Promise(resolve=>slowAnswers.push(()=>resolve(answer))) : Promise.resolve(answer);
    }});
    for (let lots=2;lots<=31;lots+=1) { rolling.input(String(lots));await settle(rolling); }
    assert.equal(count,30+8,slow?'loading':'loaded');
    slowAnswers.forEach(release=>release());
    await settle(rolling);
    assert.equal(rolling.get('as-of').dateTime,'2031-02-28');
    assert(rolling.get('reserve-price').textContent.includes('Index as of 2031-02-28'));
  }
  // Prices from two days mixed together are not asked for again at every change, only after a wait.
  let asks=0;
  const mixing=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>{
    asks+=1;
    return {ok:true,json:async()=>newer(mixing,url,{C:{index_as_of:'2031-02-28'}})};
  }});
  for (let lots=2;lots<=31;lots+=1) { mixing.input(String(lots));await flush(mixing,1000);await flush(mixing,1000); }
  assert.equal(asks,30+4);
  assert.equal(mixing.get('reserve-button').disabled,true);
  assert.deepEqual([...mixing.timers.values()].map(fn=>fn.delay),[10000]);
  // Nor when a price is corrected within the day: many changes still start one wait.
  let corrections=0;
  const corrected=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>{
    corrections+=1;
    const single=new URL(url).searchParams.get('lots')==='1';
    return {ok:true,json:async()=>newer(corrected,url,single ? {A:{list_price_cents:1}} : {})};
  }});
  for (const round of [1,2]) {
    for (let lots=2;lots<=31;lots+=1) { corrected.input(String(lots));await flush(corrected,1000);await flush(corrected,1000); }
    assert.equal(corrections,round*(30+4));
    assert.deepEqual([...corrected.timers.values()].map(fn=>fn.delay),[10000]);
    await flush(corrected); // The wait ends.
  }
  // An empty answer or a failure is not kept: the next choice asks again and can sell.
  for (const fault of ['empty','failed','corrected']) {
    let broken=true;
    const recovers=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>{
      const query=new URL(url).searchParams, faulty=broken&&query.get('lots')==='1';
      if (fault==='failed'&&faulty&&query.get('grade')==='C') return {ok:false};
      return {ok:true,json:async()=>fault==='empty'&&faulty&&query.get('grade')==='C' ? null
        : newer(recovers,url,fault==='corrected'&&faulty ? {A:{list_price_cents:1}} : {})};
    }});
    recovers.input('2');
    await settle(recovers);
    recovers.get('reserve-terms').checked=true;recovers.handlers.change();
    assert.equal(recovers.get('reserve-button').disabled,true,fault);
    assert(!/undefined|null|not a function/.test(recovers.get('reserve-price').textContent),fault);
    broken=false;
    recovers.input('3');
    await settle(recovers);
    recovers.get('reserve-terms').checked=true;recovers.handlers.change();
    assert.equal(recovers.get('reserve-button').disabled,false,fault);
  }
  // A first answer that arrives after a newer choice is ignored.
  const firsts=[];
  const outrun=setup('?step=2&unit=blocks&grade=A', {fetch:url=>new Promise(resolve=>firsts.push({url,resolve}))});
  await flush(outrun);
  outrun.input('2');outrun.input('1');
  await flush(outrun);
  const [slowFirst,fastSecond]=firsts;
  fastSecond.resolve({ok:true,json:async()=>quoteFor(outrun,fastSecond.url)});
  await settle(outrun);
  outrun.get('reserve-terms').checked=true;outrun.handlers.change();
  assert.equal(outrun.get('reserve-button').disabled,false);
  const kept=outrun.get('reserve-price').textContent;
  slowFirst.resolve({ok:true,json:async()=>quoteFor(outrun,slowFirst.url,2000)}); // Valid, but not the newest.
  await settle(outrun);
  assert.equal(outrun.get('reserve-price').textContent,kept);
  assert.equal(outrun.get('reserve-button').disabled,false,'late first answer');
  // Mixed days, a bad price or an impossible day change nothing on the page and sell nothing.
  const everyGrade=change=>Object.fromEntries(grades.map(grade=>[grade,change]));
  for (const change of [{C:{index_as_of:'2031-02-28'}},{B:{list_price_cents:undefined}},{AAA:{list_price_cents:0}},
                        {C:{grade:'B'}},everyGrade({index_as_of:'2031-02-30'}),everyGrade({index_as_of:undefined})]) {
    const mixed=setup('?step=2&unit=blocks&grade=A', {fetch:async url=>({ok:true,json:async()=>newer(mixed,url,change)})});
    const prices=()=>grades.map(grade=>mixed.radio('grade',grade).dataset.price);
    const before=prices(), day=mixed.get('as-of').dateTime;
    mixed.get('reserve-terms').checked=true;
    await settle(mixed);
    assert.deepEqual(prices(),before,JSON.stringify(change));
    assert.equal(mixed.get('as-of').dateTime,day);
    assert.equal(mixed.get('reserve-button').disabled,true);
    assert(mixed.get('reserve-price').textContent.includes('Reload'));
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
