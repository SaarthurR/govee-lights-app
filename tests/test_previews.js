// Effect tiles get the light's colors even when the state lands before the tiles (phone tunnel: 6 KB state, 539 KB previews).
const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = require('node:fs').readFileSync(`${__dirname}/../index.html`, 'utf8');
const grab = re => html.match(re)[0];
const posts = [], clip = {frames: []}, canvas = {};
clip.cv = canvas;
const button = {dataset: {}, querySelector: () => canvas};
const el = {replaceChildren() { this.firstElementChild = null; }};
const colored = [[[255, 0, 0], [0, 160, 0], [255, 255, 255]]];
const ctx = vm.createContext({
  posts, lookNames: {}, NAMES: {}, clips: [clip], setTimeout,
  cur: () => ({colors: [[255, 0, 0], [0, 160, 0], [255, 255, 255]], speed: .3, amount: .5}),
  apiFetch: async (url, o) => {
    if (o) posts.push(url);
    return {ok: true, json: async () => url === '/api/previews' ? {groups: [], effects: {wave: []}} : {wave: colored}};
  },
  $: () => el, document: {querySelectorAll: () => el.firstElementChild ? [button] : []},
  bootStep() {}, drawTimers() {}, warmStripClips() {}, tile() { el.firstElementChild = button; return button; },
});
let adapting;
ctx.syncControls = () => { adapting = vm.runInContext('adaptEffects()', ctx); };
vm.runInContext(grab(/function effectInputs\(s\) \{[\s\S]*?\n\}/) + '\n' + grab(/const blendedEffects = .*;/) + '\n' +
  grab(/let fxKey = [^;]*;\r?\nasync function adaptEffects\(\) \{[\s\S]*?\r?\n\}/) + '\n' +
  grab(/async function loadPreviews\(\) \{[\s\S]*?\r?\n\}/), ctx);
(async () => {
  await vm.runInContext('adaptEffects()', ctx);  // the first state poll: no tiles yet
  assert.deepEqual(posts, []);
  await vm.runInContext('loadPreviews()', ctx);  // the big previews land later
  await adapting;
  assert.deepEqual(posts, ['/api/effect-previews']);
  assert.deepEqual(clip.frames, colored);
  console.log('Previews: effect tiles built after the state still get the light’s colors.');
})();

// A mixed power restore keeps both looks. A deliberate All effect tap applies the previewed settings.
const outdoor = {on:true, effect:'chase', speed:.65, amount:.5, colors:colored[0]};
const court = {...outdoor, effect:'march', speed:.35, amount:.52};
const picker = vm.createContext({light:'all', cur:()=>outdoor, outdoor, court});
vm.runInContext(grab(/const AMOUNT = .*;/) + '\n' + grab(/const NO_SPEED = .*;/) + '\n' +
  grab(/function effectInputs\(s\) \{[\s\S]*?function effectSettings\(effect\) \{[\s\S]*?\n\}/) + '\n' +
  grab(/function samePlayback\(a, b\) \{[\s\S]*?\n\}/), picker);
const check = code => vm.runInContext(code, picker);
vm.runInContext(grab(/const same = .*;/), picker);
assert.equal(check('samePlayback(outdoor, court)'), false);
assert.equal(check('samePlayback({...outdoor, effect:"march"}, court)'), false);
assert.equal(check('const apply = effectSettings("march"); samePlayback({...outdoor,...apply}, {...court,...apply})'), true);
assert.equal(check('apply.speed'), .65);
assert.equal(check('apply.amount'), .5);
assert.equal(check('AMOUNT[apply.effect]'), undefined);

// Live controls describe what changes on the selected lights.
vm.runInContext(grab(/function hasMotion\(s\) \{[\s\S]*?\n\}/) + '\n' +
  grab(/function amountText\(v\) \{[\s\S]*?\n\}/), picker);
assert.equal(check('amountText(.5)'), '4 bulbs');
assert.equal(check('amountText(.15)'), '1 bulb');
assert.equal(check('hasMotion(outdoor)'), true);
for (const effect of ['wave','smoothwave','chase','march','aurora','comet','twinkle']) {
  assert.equal(check(`hasMotion({effect:"${effect}",colors:[[1,2,3],[1,2,3]]})`), false);
}
for (const effect of ['fire','shimmer','breathe','rainbow']) {
  assert.equal(check(`hasMotion({effect:"${effect}",colors:[[1,2,3]]})`), true);
}
