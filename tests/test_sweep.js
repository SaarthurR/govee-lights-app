// A new look runs down the preview one bulb at a time; brightness, speed and amount are not a new look.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
// the page script must compile: a name declared twice (e.g. a second `let shown`) blanks the whole app
for (const [, js] of html.matchAll(/<script>([\s\S]*?)<\/script>/g)) new (require('node:vm').Script)(js);
const SWEEP_MS = +html.match(/const SWEEP_MS = (\d+)/)[1];
const lookOf = eval(html.match(/const lookOf = (s => .*?);\r?\n/)[1]);
const sweepFront = eval(html.match(/const sweepFront = (\(ms, n\) => .*?);/)[1]);
const s = {on: true, effect: 'wave', colors: [[255, 0, 0]], speed: .5, amount: .3, brightness: 80, scene: null, animation: null, kelvin: 2700, bulbs: null};
assert.equal(lookOf({...s, brightness: 20, speed: .9, amount: .1}), lookOf(s), 'sliders do not sweep');
for (const k of ['on', 'effect', 'colors', 'scene', 'animation', 'kelvin', 'bulbs']) assert.notEqual(lookOf({...s, [k]: 'x'}), lookOf(s), k + ' sweeps');
assert.equal(sweepFront(0, 132), 0);
assert.equal(sweepFront(SWEEP_MS / 2, 132), 66, 'half way, half the bulbs');
assert.equal(sweepFront(SWEEP_MS, 132), 132, 'done at the end');
assert.ok(SWEEP_MS <= 600, 'quick');
assert.ok(html.includes("!matchMedia('(prefers-reduced-motion: reduce)').matches && onStrip.length"), 'reduced motion shows at once');
console.log('Sweep: a new look runs down the preview bulb by bulb; sliders and reduced motion do not sweep.');
