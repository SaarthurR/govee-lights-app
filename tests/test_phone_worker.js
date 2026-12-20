// A relay can send the headers and then stall before the shell has any retry code.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const events = {}, cached = {}, origin = 'https://example.test';
let abort;
const context = {
  self:{location:{origin}, addEventListener(name, handler) { events[name] = handler; }},
  caches:{async open() { return {match:async () => cached}; }},
  AbortController, URL, setTimeout(fn) { abort = fn; }, clearTimeout() { abort = null; },
  async fetch(request, {signal}) {
    return {headers:{get:() => '1'}, clone:() => ({
      arrayBuffer:() => new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason)))
    })};
  }
};
vm.runInNewContext(fs.readFileSync(__dirname + '/../phone-worker.js', 'utf8'), context);
let response;
events.fetch({request:{url:origin, mode:'navigate'}, respondWith(p) { response = p; }});
setImmediate(async () => {
  assert.ok(abort, 'keep the navigation deadline until the body arrives');
  abort();
  assert.equal(await response, cached);
  console.log('Stalled phone HTML falls back to the cached status page.');
});
