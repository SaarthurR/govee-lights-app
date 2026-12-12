// Bulb selection works like a file list: click toggles, shift-click selects or clears the range from the last
// clicked bulb (the clicked bulb's state decides which), and shift + drag carries that choice across bulbs.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const start = html.indexOf('function selectRange'), code = html.slice(start, html.indexOf("$('strip').addEventListener", start));
const context = {sel: new Set(), last: null, sweep: null, coneTree: () => false};
vm.createContext(context);
vm.runInContext(code.replace('let sweep = null;', ''), context);
const picked = () => [...context.sel].sort((a, b) => a - b).join();
const click = (i, shift = false) => context.clickBulb(i, shift);

click(3); assert.equal(picked(), '3');
click(3); assert.equal(picked(), '', 'a second click toggles it off');
click(2); click(6, true); assert.equal(picked(), '2,3,4,5,6', 'shift-click selects the range from the last clicked bulb');
click(4, true); assert.equal(picked(), '2,3', 'shift-click on a selected bulb clears the range from the last clicked bulb');
context.sel = new Set([2, 3, 4, 5, 6]); context.last = 2;
click(5, true); assert.equal(picked(), '6', 'the last clicked bulb is cleared with its range');
context.sel = new Set([1]); context.last = null;
click(4, true); assert.equal(picked(), '1,4', 'shift-click with no earlier click just toggles that bulb');

// shift + drag: the first bulb's state decides add or remove; dragging back shrinks the sweep again
context.sel = new Set(); context.last = null;
let add = click(2, true); context.sweep = {base: new Set(context.sel), from: 2, add};
context.sweepTo(5); assert.equal(picked(), '2,3,4,5');
context.sweepTo(3); assert.equal(picked(), '2,3', 'moving back unselects what the sweep passed');
context.sweepTo(0); assert.equal(picked(), '0,1,2');
context.sel = new Set([0, 1, 2, 3, 4, 5, 6, 7]); context.last = null;
add = click(5, true); context.sweep = {base: new Set(context.sel), from: 5, add};
assert.equal(add, false);
context.sweepTo(2); assert.equal(picked(), '0,1,6,7', 'starting on a selected bulb clears what the drag crosses');
assert.equal(context.last, 2, 'the drag end is the next shift-click anchor');
console.log('Bulbs: click toggles, shift-click and shift + drag select or clear a range.');
