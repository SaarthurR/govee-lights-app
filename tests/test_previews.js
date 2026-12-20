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
vm.runInContext(grab(/const blendedEffects = .*;/) + '\n' +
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
