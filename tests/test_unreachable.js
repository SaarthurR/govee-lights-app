// The page's words: one status per state, and no success message before the light answers.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = require('node:fs').readFileSync(`${__dirname}/../index.html`, 'utf8');
const section = (a, b) => html.slice(html.indexOf(a), html.indexOf(b, html.indexOf(a)));

const said = [], shown = {}, controls = [{toggleAttribute(_, v) { this.off = v; }}];
const element = {hidePopover() {}, classList: {toggle() {}}};
let clock = 0;
const context = vm.createContext({
  state: {lights: {}}, light: 'a', toast: m => said.push(m), performance: {now: () => clock},
  and: a => a.join(' and '), nameOf: k => ({a: 'Porch', b: 'Tree'})[k], location: {hostname: 'localhost'}, navigator: {platform: 'MacIntel'},
  document: {querySelectorAll: q => q.startsWith('#undo') ? controls : []}, $: () => element, sel: new Set(),
  previewTheme() {}, askOpen() {}, draw() {}, optBefore: null, page: 'control',
});
const run = code => vm.runInContext(code, context);
run('const ids = () => Object.keys(state.lights);' + section('const up =', 'const perBulb'));
run(section('let unproven', 'const set ='));
run(section('const HOST', 'function alertUI(') + 'function alertUI(msg, fix, wait) { status = [msg, msg && fix, !!wait]; }; var status;');

const ok = {reachable: true}, lost = {reachable: false, error: 'no answer', reconnecting: true};
const status = (light, lights) => { context.light = light; context.state.lights = lights; run('syncReach()'); return [...context.status, controls[0].inert]; };
const gaveUp = {...lost, reconnecting: false};
assert.deepEqual(status('a', {a: ok, b: lost}), ['', '', false, false]);
assert.deepEqual(status('b', {a: ok, b: lost}), ['Reconnecting', '', true, true]);
assert.deepEqual(status('b', {a: ok, b: gaveUp}), ['Can’t reach Tree.', 'Reconnect', false, true]);
assert.deepEqual(status('all', {a: ok, b: lost}), ['Reconnecting to Tree', '', true, false]);
assert.deepEqual(status('all', {a: gaveUp, b: ok}), ['Can’t reach Porch.', 'Reconnect', false, false]);
assert.equal(run('lead()'), 'b', 'All shows the light that answers');
assert.deepEqual(status('all', {a: gaveUp, b: gaveUp}), ['Can’t reach your lights.', 'Reconnect', false, true]);
assert.deepEqual(status('a', {a: {...lost, away: true}, b: lost}), ['This Mac isn’t on your lights’ Wi-Fi.', '', false, true]);
assert.equal(status('a', {a: {...lost, away: true}, b: ok})[0], 'Reconnecting', 'another light answers, so the Wi-Fi is right');
assert.deepEqual(status('a', {a: {...ok, error: 'missed a command', reconnecting: true}}), ['Sending your look again', '', true, false]);
assert.deepEqual(status('', {}), ['', '', false, false], 'no lights: nothing to reconnect');

const sent = {a: {...ok, unconfirmed: true}};
const send = () => { context.sent = sent; run("toastWhenTrue('Porch turned on', sent)"); };
const poll = lights => { context.sent = lights; run('settleToast(sent)'); };
send(); poll(sent);
assert.deepEqual(said, [], 'sent is not done');
poll({a: ok}); poll({a: ok});
assert.deepEqual(said.splice(0), ['Porch turned on'], 'said once, after the answer');
send(); poll({a: lost}); poll({a: ok});
assert.deepEqual(said, [], 'a light that was lost never took the change');
send(); clock = 9000; poll({a: ok});
assert.deepEqual(said, [], 'a late answer is old news');
run("toastWhenTrue('Saved')");
assert.deepEqual(said, ['Saved']);
console.log('unreachable: status, controls and success messages ok');
