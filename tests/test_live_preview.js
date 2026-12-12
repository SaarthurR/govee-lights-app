const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const context = vm.createContext({atob, performance:{now:() => 200}});
const run = code => vm.runInContext(code, context);
run(html.slice(html.indexOf('let clockOffset'), html.indexOf('function scheduleStrip')));
run(`
  const clip = (tick, blend) => ({
    tick, fps:12, blend, frames:[[0, 10, 20], [100, 110, 120], [200, 210, 220]].map(c => Uint8Array.from(c)),
  });
  const rgb = (clip, now, key = 'a') => samplePreview(clip, key, now).join(',');
  const s = {capabilities: {bulbs:1}};
  acceptPreview({preview:{light:'a', at:1100, tick:12, fps:12, blend:true, rgb:'AAoUZG54'}, lights:{a:s}}, 0);
`);
assert.equal(run('previewTime(100)'), 1100, 'server midpoint establishes clock offset');
assert.equal(run('s.preview.frames.map(f => f.join(",")).join("|")'), '0,10,20|100,110,120');
assert.equal(run('rgb(clip(12, true), 125)'), '150,160,170', 'smooth RGB between adjacent ticks');
assert.equal(run('rgb(clip(12, false), 125, "b")'), '100,110,120', 'step effects have exact server colors');
assert.equal(run('rgb(clip(12, true), 250, "a")'), '200,210,220', 'hold when the buffer ends');
assert.equal(run('const fresh = clip(15, true); rgb(fresh, 300)'), '200,210,220', 'start recovery from the held frame');
assert.equal(run('rgb(fresh, 375)'), '175,185,195', 'recover gradually on the live clock');
assert.equal(run('rgb(fresh, 375, "new-look")'), '150,160,170', 'a new look wins immediately');
assert.equal(run('samplePreview(null, "new-look", 375)'), undefined, 'an optimistic edit discards the old clip');
assert.equal(run('rgb(clip(12, false), 400, "step")'), '200,210,220');
assert.equal(run('const freshStep = clip(17, false); rgb(freshStep, 450, "step")'), '200,210,220');
assert.equal(run('rgb(freshStep, 505, "step")'), '100,110,120', 'stepped recovery resumes at the next tick');
assert.equal(run('syncPreviewClock(1000, 400, 600); previewTime(515)'), 1513.5, 'slew a clock correction');
assert.equal(run('previewTime(510)'), 1513.5, 'playback time never moves backwards');
assert.ok(run('const target = clockTarget; syncPreviewClock(7000, 600, 4600); Math.abs(clockTarget - target) < 2'), 'a stalled poll scarcely changes the clock estimate');
console.log('Live preview clock, decoding, interpolation, steps, expiry, recovery and look changes passed.');
