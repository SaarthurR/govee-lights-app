// A finger that starts on a slider and moves up/down (a page scroll) must not change it; a sideways drag must.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8').replace(/\r\n/g, '\n');
const start = html.indexOf('function wireRange(r)');
const src = html.slice(start, html.indexOf('\n}\n', start) + 2);

function makeSlider() {
  const on = {}, inputs = [];
  const row = {addEventListener: (t, f) => { on[t] = f; }, setPointerCapture() {}};
  const r = {parentElement: row, min: '0', max: '100', value: '50', classList: {add() {}, remove() {}},
    getBoundingClientRect: () => ({left: 0, width: 100, top: 0, bottom: 46}), addEventListener() {},
    dispatchEvent: e => inputs.push([e.type, r.value])};
  row.r = r;
  const ctx = vm.createContext({light: 'a', rangeStarts: new WeakSet(), sliderTick() {}, slid() {}, setTimeout: () => 1, clearTimeout() {},
    getComputedStyle: () => ({getPropertyValue: () => '0px'}), Event: class { constructor(t) { this.type = t; } }, Math, parseFloat});
  vm.runInContext(src, ctx); ctx.wireRange(r);
  const ev = (type, x, y) => on[type]({target: row, pointerId: 1, pointerType: 'touch', clientX: x, clientY: y});
  return {r, ev, inputs};
}

const up = makeSlider();
up.ev('pointerdown', 90, 20); [3, 6, 9, 15, 30].forEach(d => up.ev('pointermove', 91, 20 - d)); up.ev('pointercancel', 91, -10);
assert.equal(up.r.value, '50'); assert.deepEqual(up.inputs, [], 'a vertical scroll sends nothing');

const side = makeSlider();
side.ev('pointerdown', 20, 20); [24, 30, 45, 60].forEach(x => side.ev('pointermove', x, 21)); side.ev('pointerup', 60, 21);
assert.equal(+side.r.value, 60); assert.equal(side.inputs.at(-1)[0], 'change');

const tap = makeSlider();
tap.ev('pointerdown', 80, 20); tap.ev('pointerup', 80, 20);
assert.equal(+tap.r.value, 80, 'a tap still sets the value where the finger lands');
console.log('Slider scroll guard: vertical scroll ignored, sideways drag and tap set the value.');
