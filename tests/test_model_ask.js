// Run with node tests/test_model_ask.js: which light gets the new-model popup, and when it asks again.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const code = 'const reportURL' + html.split('const reportURL')[1].split('\nlet modelLight')[0];
const ctx = vm.createContext({URLSearchParams});
vm.runInContext(code + '\nthis.newModel = newModel; this.reportURL = reportURL;', ctx);
const lights = {a: {sku: 'H805D', known: true}, b: {sku: 'H6840', known: false}, c: {sku: 'H6056', known: true, untested: true, capabilities: {bulbs: 12}}};
assert.equal(ctx.newModel(lights, {}, false).sku, 'H6840');                                      // first popup any time; tested models never
assert.equal(ctx.newModel(lights, {H6840: {asks: 1, uses: 5}}, false).sku, 'H6056');             // follow-up never mid-use
assert.equal(ctx.newModel(lights, {H6840: {asks: 1, uses: 2}, H6056: {done: true}}, true), undefined);  // not used enough yet; reported = never
assert.equal(ctx.newModel(lights, {H6840: {asks: 1, uses: 3}, H6056: {done: true}}, true).sku, 'H6840');  // used, app just opened
assert.equal(ctx.newModel(lights, {H6840: {asks: 3, uses: 9}, H6056: {done: true}}, true), undefined);  // 3 asks max
assert.equal(new URL(ctx.reportURL(lights.c)).searchParams.get('slots'), '12');
console.log('New-model popup: right light, follow-up only after use and on opening, stops after a report or 3 asks.');
