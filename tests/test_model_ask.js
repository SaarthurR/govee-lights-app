// Run with node tests/test_model_ask.js: which light gets the new-model popup, and when it asks again.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const code = html.split('const reportURL')[1].split('\nlet modelLight')[0];
const store = {};
const ctx = vm.createContext({URLSearchParams, kept: k => store[k], JSON});
vm.runInContext('const reportURL' + code + '\nthis.newModel = newModel; this.reportURL = reportURL;', ctx);
const day = 864e5, now = 10 * day;
const lights = {a: {sku: 'H805D', known: true}, b: {sku: 'H6840', known: false}, c: {sku: 'H6056', known: true, untested: true, capabilities: {bulbs: 12}}};
assert.equal(ctx.newModel(lights, now).sku, 'H6840');                       // tested models never ask
store['model:H6840'] = JSON.stringify({at: now - 1000, asks: 1});
assert.equal(ctx.newModel(lights, now).sku, 'H6056');                       // just asked: next model
store['model:H6056'] = JSON.stringify({done: true});
assert.equal(ctx.newModel(lights, now), undefined);                         // reported: never again
assert.equal(ctx.newModel(lights, now + day).sku, 'H6840');                 // a day later: the follow-up
store['model:H6840'] = JSON.stringify({at: 0, asks: 3});
assert.equal(ctx.newModel(lights, now + day), undefined);                   // 3 asks max
assert.equal(new URL(ctx.reportURL(lights.c)).searchParams.get('slots'), '12');
console.log('New-model popup: right light, waits a day, stops after a report or 3 asks.');
