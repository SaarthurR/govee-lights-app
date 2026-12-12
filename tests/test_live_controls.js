// Exercise the real write queue and refresh guards with controllable HTTP replies.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const section = (a, b) => html.slice(html.indexOf(a), html.indexOf(b, html.indexOf(a)));

const reads = [], writes = [], toasts = [], timers = new Map();
const waiting = list => new Promise(resolve => list.push(resolve));
const light = (on, brightness = 70) => ({on, brightness, capabilities:{bulbs:1}});
const view = () => run('state.lights.a');
const json = value => ({ok:true, json:async () => value});
const context = vm.createContext({
  light:'a', state:{lights:{a:light(true), b:light(true)}}, ids:()=>['a', 'b'], where:()=>context.light,
  lead:()=>context.light, performance,
  fetch: (path, init) => init?.method === 'POST'
    ? new Promise(resolve => writes.push({body:JSON.parse(init.body), resolve})) : waiting(reads),
  toast: (...args) => toasts.push(args),
  setTimeout: f => { const key = timers.size + 1; timers.set(key, f); return key; },
  clearTimeout: key => timers.delete(key),
  $: () => ({classList:{toggle() {}}}), lookOf: s => String(s.on), markTabs() {}, syncControls() {}, draw() {}, bootStep() {},
  feedbackURL() {}, drawUpdate() {}, modelAsk() {}, needLan() {}, refreshPhone() {}, fixLight() {}, drawTabs() {},
  setupOpen:false, welcomeDone:true, page:'control',
});
const run = code => vm.runInContext(code, context);
run(section('const OFFLINE', '// previews:'));
run(section('let disconnected =', '// A poll refreshes'));
run('confirmedLights = state.lights');

(async () => {
  const old = run('refresh(true)');
  const power = run('set({on:false})');
  assert.equal(view().on, false);
  const during = run('refresh(true)');
  reads.shift()(json({lights:{a:light(true), b:light(true)}}));
  await old;
  assert.equal(view().on, false, 'a state request started before the tap cannot undo it');

  writes.shift().resolve(json({ok:true, lights:{a:light(false, 68)}}));
  await power;
  reads.shift()(json({lights:{a:light(true), b:light(true)}}));
  await during;
  assert.equal(view().on, false, 'an old reply that arrives after the write is ignored');
  assert.equal(view().brightness, 68, 'use the server-confirmed value');

  const rejected = run('set({on:true})');
  assert.equal(view().on, true);
  writes.shift().resolve(json({error:'Rejected'}));
  await rejected;
  assert.equal(view().on, false);
  assert.deepEqual(toasts.at(-1), ['Rejected', true]);
  reads.shift()(json({lights:{a:light(false, 68), b:light(true)}}));

  const early = run('refresh(true)'), late = run('refresh(true)');
  const [earlyReply, lateReply] = reads.splice(0);
  lateReply(json({lights:{a:light(false, 72), b:light(true)}})); await late;
  earlyReply(json({lights:{a:light(false, 68), b:light(true)}})); await early;
  assert.equal(view().brightness, 72, 'a slower read cannot replace a newer read');

  const drag = run('(() => { const group = {}; return n => set({brightness:n}, "", {group, delay:100}); })()');
  drag(35); const first = drag(40);
  assert.equal(view().brightness, 40);
  assert.equal(writes.length, 0);
  const [timer, tick] = [...timers][0]; timers.delete(timer); tick();
  const intermediate = writes.shift();
  assert.equal(intermediate.body.settings.brightness, 40);
  const final = drag(62);
  context.light = 'b';
  const other = run('set({on:false})');
  assert.equal(view().brightness, 62);
  intermediate.resolve(json({ok:true, lights:{a:light(false, 40)}}));
  await first;
  const released = writes.shift();
  assert.equal(released.body.light, 'a');
  assert.equal(released.body.settings.brightness, 62);
  assert.equal(released.body.again, true);
  assert.equal(view().brightness, 62);
  released.resolve(json({ok:true, lights:{a:light(false, 62)}}));
  await final;
  const switched = writes.shift();
  assert.equal(switched.body.light, 'b');
  switched.resolve(json({ok:true, lights:{b:light(false)}}));
  await other;
  assert.equal(context.state.lights.b.on, false);
  console.log('Live controls: stale and out-of-order polls, server reconciliation, rollback, throttled edits and target isolation passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
