// "All" schedule: a timer every light has with the same settings shows once; the rest stay under their light.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const extract = (start, end) => html.slice(html.indexOf(start), html.indexOf(end, html.indexOf(start)));
const context = {};
vm.createContext(context);
vm.runInContext(extract('const timerKey', 'function timerRow('), context);
const timer = (id, time, action, more = {}) => ({id, time, action, days: [0, 1, 2, 3, 4, 5, 6], enabled: true, ...more});

// his real schedule: both lights turn on at sunset -15; each turns off at its own time
const sched = {
  outdoor: {use: true, timers: [timer('a1', 'sunset-15', 'on'), timer('a2', '00:00', 'off')]},
  court: {use: true, timers: [timer('b1', 'sunset-15', 'on', {theme: null}), timer('b2', '22:30', 'off')]},
};
let {shared, own} = context.shareTimers(['outdoor', 'court'], sched);
assert.equal(shared.length, 1);  // one row for the timer both lights have
assert.deepEqual([shared[0].outdoor.id, shared[0].court.id], ['a1', 'b1']);  // each light keeps its own id for edits
assert.deepEqual(Array.from(own.outdoor, t => t.id), ['a2']);
assert.deepEqual(Array.from(own.court, t => t.id), ['b2']);

// any difference (days, enabled, theme, sunset offset) keeps them apart
for (const diff of [{days: [0, 1, 2, 3, 4]}, {enabled: false}, {theme: 'Ember'}, {time: 'sunset-20'}]) {
  const s = {outdoor: sched.outdoor, court: {use: true, timers: [{...sched.court.timers[0], ...diff}, sched.court.timers[1]]}};
  ({shared, own} = context.shareTimers(['outdoor', 'court'], s));
  assert.equal(shared.length, 0, JSON.stringify(diff));
  assert.equal(own.outdoor.length + own.court.length, 4);
}

// all shared: no per-light timers left; duplicates pair one to one
const same = {x: {timers: [timer('x1', '07:00', 'on'), timer('x2', '07:00', 'on')]}, y: {timers: [timer('y1', '07:00', 'on')]}};
({shared, own} = context.shareTimers(['x', 'y'], same));
assert.equal(shared.length, 1); assert.deepEqual(Array.from(own.x, t => t.id), ['x2']); assert.equal(own.y.length, 0);

// one light picked: nothing is shared, its timers are its own
({shared, own} = context.shareTimers(['outdoor'], sched));
assert.equal(shared.length, 0); assert.equal(own.outdoor.length, 2);
console.log('Schedule All: shared timers show once, different ones stay per light.');
