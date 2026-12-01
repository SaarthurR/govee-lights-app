// Release notes in the update card: headings, bullets, bold, code and http links render; anything else stays text.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const start = html.indexOf('function md('), code = html.slice(start, html.indexOf('// the update card', start));
const node = tag => ({tag, kids: [], append(...xs) { this.kids.push(...xs); }});
const show = n => typeof n === 'string' ? n : n.textContent !== undefined ? `<${n.tag}${n.href ? ` ${n.href}` : ''}>${n.textContent}` : `<${n.tag}>${n.kids.map(show).join('')}`;
const context = {document: {createDocumentFragment: () => node('#'), createElement: node}};
vm.createContext(context);
vm.runInContext(code, context);
const render = text => context.md(text).kids.map(show).join('\n');

assert.equal(render('## What’s new\n- **Faster** scenes\n* Fixes `timer` bugs\n\nThanks [all](https://github.com/x).'),
  '<h3>What’s new\n<ul><li><b>Faster scenes<li>Fixes <code>timer bugs\n<p>Thanks <a https://github.com/x>all.');
assert.equal(render('### Small\n#### Smaller'), '<h4>Small\n<h4>Smaller');
assert.equal(render('- one\n\n- two'), '<ul><li>one\n<ul><li>two', 'a blank line ends the list');
assert.equal(render('[run](javascript:alert(1)) <img src=x onerror=alert(1)>'), '<p>[run](javascript:alert(1)) <img src=x onerror=alert(1)>',
  'only http links become links; html stays text');
console.log('Update card: release notes render headings, bullets, bold, code and http links, nothing else.');
