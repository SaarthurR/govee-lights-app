// JS selection/refresh checks using the page's actual functions; no browser needed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const extract = (start, end) => html.slice(html.indexOf(start), html.indexOf(end, html.indexOf(start)));
const context = {
  performance, AbortSignal, AbortController,
  light: '', page: 'control', state: {lights: {}}, localStorage: {light: 'forgotten'},
  ids() { return Object.keys(context.state.lights); },
  pickTab(k) { context.light = k; },
};
vm.createContext(context);
vm.runInContext(extract('function fixLight()', 'async function loadGovee()'), context);
context.fixLight(); assert.equal(context.light, '');
context.state.lights.a = {name: 'First'};
context.fixLight(); assert.equal(context.light, 'a'); // first run after welcome
context.state.lights.a.name = 'Renamed';
context.fixLight(); assert.equal(context.light, 'a');
context.state.lights.b = {name: 'Second'};
context.light = 'all'; context.fixLight(); assert.equal(context.light, 'all');
context.light = 'forgotten'; context.fixLight(); assert.equal(context.light, 'a');
delete context.state.lights.a; context.fixLight(); assert.equal(context.light, 'b');
delete context.state.lights.b; context.fixLight(); assert.equal(context.light, '');

// A light switch can expose controls before its selected-frame poll arrives.
const paintButton = {disabled: false};
const drawContext = {
  performance, controlWrites: [],
  light: 'a', state: {lights: {a: {frame: [[1, 2, 3]]}, b: {}}}, sel: new Set([0]),
  ids() { return Object.keys(drawContext.state.lights); }, selected: () => drawContext.light === 'all' ? Object.keys(drawContext.state.lights) : [drawContext.light], cur: () => null, paintHex: () => '#ffffff', pickerFor: null,
  $: id => id === 'paintBtn' ? paintButton : {classList: {toggle() {}}, querySelectorAll: () => [], style: {}},
};
vm.createContext(drawContext);
vm.runInContext(extract('function draw()', 'function selectEvery('), drawContext);
drawContext.draw(); assert.equal(paintButton.disabled, false);
drawContext.light = 'b'; drawContext.draw(); assert.equal(paintButton.disabled, true);
drawContext.light = 'all'; drawContext.draw(); assert.equal(paintButton.disabled, true);
drawContext.state.lights.b.frame = [[4, 5, 6]];
drawContext.draw(); assert.equal(paintButton.disabled, false);

(async () => {
  // A setup POST must not resolve until the fresh selection is available.
  let release;
  Object.assign(context, {
    fetch: async () => ({ok:true, json: async () => ({ok: true})}),
    refresh: () => new Promise(resolve => { release = resolve; }),
  });
  vm.runInContext(extract('const OFFLINE', 'const set ='), context);
  let done = false;
  const posting = context.post('/api/lights', {}, null).then(() => { done = true; });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(done, false);
  release(); await posting; assert.equal(done, true);

  // Ask owns its error bubble. Neither a server rejection nor a lost response gets a second toast.
  const notices = [];
  context.toast = (...args) => notices.push(args);
  context.refresh = async () => {};
  context.fetch = async () => ({ok:false, json:async () => ({error:'Connection failed'})});
  assert.equal((await context.post('/api/ask', {})).error, 'Connection failed');
  context.fetch = async () => { throw Error('offline'); };
  assert.match((await context.post('/api/ask', {})).error, /reach/);
  assert.deepEqual(notices, []);
  await context.post('/api/theme', {});
  assert.equal(notices.length, 1);

  const elements = {setupDone: {firstElementChild: {textContent: 'Done'}}};
  const element = () => ({hidden: false, value: '', style: {}, classList: {toggle() {}, add() {}, remove() {}}, close() {},
    replaceChildren() {}, setAttribute() {}, querySelectorAll: () => [], parentElement: {}});
  Object.assign(context, {
    $: id => elements[id] ||= element(),
    document: {querySelectorAll: () => [], createElement: element},
    setupOpen: true, wsteps: ['hello'], wat: 0, welcomeDone: false,
    scrollTo() {}, drawTabs() {}, syncControls() {}, draw() {}, feedbackURL: () => '', needLan() {}, drawUpdate() {}, modelAsk() {}, refreshPhone() {}, bootStep() {}, bootEnd() {}, booting: () => false, updStep: '',
  });
  vm.runInContext(extract('function showSetup()', 'async function useAsk('), context);
  vm.runInContext(extract('function closeSetup()', 'function step('), context);
  context.showSetup();
  assert.equal(elements.setupDone.hidden, false);
  assert.equal(elements.setupDone.firstElementChild.textContent, 'Use without lights');
  context.closeSetup();
  assert.equal(elements.app.hidden, false);
  let welcomes = 0;
  context.openWelcome = () => { welcomes++; };
  context.fetch = async () => ({ok: true, json: async () => ({lights: {}, claude: true, ask: true, version: "test"})});
  vm.runInContext(extract('let confirmedLights =', '// previews:'), context);
  vm.runInContext(extract('let disconnected =', 'async function poll()'), context);
  await context.refresh(); await context.refresh();
  assert.equal(welcomes, 0);
  assert.equal(elements.askCard.hidden, false);
  assert.equal(elements.noLights.hidden, false); // skipped setup still offers Find lights
  let reloaded = 0, cleared = 0;
  context.location = {reload() { reloaded++; }};
  let clock = 0, shown = 0;
  context.Date = {now: () => clock};
  elements.linkDown = {set hidden(value) { if (value) cleared++; else shown++; }};
  const down = async () => { context.fetch = async () => { throw Error('restarting'); }; await context.refresh(); };
  const up = async version => { context.fetch = async () => ({ok: true, json: async () => ({lights: {}, update: {version}})}); await context.refresh(); };
  await up('old'); clock = 1000; await down(); clock = 4000; await down();
  assert.equal(shown, 0); // a short restart shows no red alert
  clock = 7000; await down();
  assert.equal(shown, 1); // gone for 5 s: now say so
  await up('old');
  assert.equal(cleared, 1);
  // an update: one restart (launchd alone restarts a Mac app), quiet, then the new page as soon as the new server holds for 0.4 s
  clock = 10000; await down(); clock = 12500; await down();
  assert.equal(shown, 1); // the restart stays quiet
  clock = 13000; await up('new'); clock = 13300; await up('new');
  assert.equal(reloaded, 0);
  clock = 13400; await up('new');
  assert.equal(reloaded, 1);


  // Sending immediately after setup waits for refresh before choosing a light.
  context.state = {lights: {}}; context.light = '';
  let selected;
  context.refresh = async () => { context.state.lights.a = {name: 'First'}; };
  Object.assign(context, {asking: false, bubble: element, expireIn() {}, loadThemes() {}, loadSchedule() {}, goChips() {},
    post: async () => { selected = context.light; return {say: 'Done'}; }});
  vm.runInContext(extract('async function ask(', "apiFetch('/api/chat')"), context);
  await context.ask('question');
  assert.equal(selected, 'a');

  // Two taps while the phone is waiting must create only one option trial.
  let finishTrial, trials = 0;
  const trial = () => { trials++; return new Promise(resolve => { finishTrial = resolve; }); };
  const options = vm.createContext({light:'a', post:trial, queueControl:trial,
    document:{querySelectorAll:()=>[]}, optBar() {}});
  vm.runInContext('let optBefore = null;' + extract('async function tryOption(', 'function optBar('), options);
  const box = element(), card = {look:{effect:'wave'}, classList:{contains:()=>false}};
  const first = options.tryOption(box, card, 'Wave');
  const second = options.tryOption(box, card, 'Wave');
  assert.equal(trials, 1);
  finishTrial({ok:true});
  await Promise.all([first, second]);

  // macOS Local Network step: stays while not allowed (each poll of /api/state), goes on by itself once it is.
  let now = 0, steps = 0, closed = 0, posted = [];
  const lan = l => { context.state = {lights: {}, lan: l}; context.needLan(); };
  for (const k of Object.keys(elements)) delete elements[k];
  Object.assign(context, {Date: {now: () => now}, hideQR() {}, showSetup() {}, wsteps: ['hello', 'network', 'find', 'done'], wat: 1, setupOpen: true,
    step(d) { steps++; context.wat += d; }, closeSetup() { closed++; context.wsteps = null; context.setupOpen = false; },
    post: async path => { posted.push(path); }});
  vm.runInContext(extract('let netAt', 'function closeSetup()'), context);
  lan({asked: false, allowed: 'unknown', fallback: false});
  assert.equal(elements.netGo.hidden, false); assert.equal(elements.netTitle.textContent, 'Local network access');
  await context.allowLan(); assert.deepEqual(posted, ['/api/network']);
  lan({asked: true, allowed: false, fallback: false});  // the macOS alert is up
  assert.equal(elements.netGo.hidden, true); assert.equal(elements.netWait.hidden, false); assert.equal(elements.netOff.hidden, true);
  now = 16000; lan({asked: true, allowed: false, fallback: false});  // clicked Don't Allow
  assert.equal(elements.netTitle.textContent, 'Access is off'); assert.equal(elements.netOff.hidden, false); assert.equal(context.wat, 1);
  lan({asked: true, allowed: false, fallback: true});
  assert.equal(elements.netFix.hidden, false); assert.equal(elements.netOff.hidden, true); assert.equal(steps, 0);
  lan({asked: true, allowed: true, fallback: false});
  assert.equal(steps, 1); assert.equal(context.wat, 2);  // on to Find lights
  context.wsteps = null; context.wat = 0; context.setupOpen = false;
  lan({asked: true, allowed: false, fallback: false});  // turned off later: blocker over every page
  assert.deepEqual([...context.wsteps], ['network']); assert.equal(context.setupOpen, true);
  lan({asked: true, allowed: false, fallback: false}); assert.equal(closed, 0);
  lan({asked: true, allowed: true, fallback: false}); assert.equal(closed, 1);
  lan({asked: true, allowed: true, fallback: false}); assert.equal(context.wsteps, null);  // not macOS, or allowed: never shown
  console.log('Ask selection: empty/all/stale/renamed/forgotten/welcome and awaited setup refresh passed.');
  console.log('Local Network step: waits, shows the off and install help, advances and unblocks once allowed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
