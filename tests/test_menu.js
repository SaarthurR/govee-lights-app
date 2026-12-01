// Theme "…" menu: one menu, one trigger marked open, even when the browser merges a close and a quick reopen
// into a single toggle event (open -> open), as it does when another "…" is clicked while the menu is up.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(`${__dirname}/../index.html`, 'utf8');
const extract = (start, end) => html.slice(html.indexOf(start), html.indexOf(end, html.indexOf(start)));
const listeners = {};
const menu = {
  open: false, offsetHeight: 80, offsetWidth: 168, style: {}, firstElementChild: {focus() {}},
  addEventListener: (type, fn) => { listeners[type] = fn; }, contains: () => false,
  showPopover() { this.open = true; },
  hidePopover() { listeners.beforetoggle({newState: 'closed'}); this.open = false; },  // toggle comes later, if at all
};
const trigger = name => ({name, attrs: {}, isConnected: true, setAttribute(k, v) { this.attrs[k] = v; }, focus() {},
  getBoundingClientRect: () => ({top: 100, bottom: 130, right: 300})});
const context = {$: id => id === 'themeMenu' ? menu : null, performance: {now: () => 1000}, innerHeight: 900, innerWidth: 1440, document: {activeElement: null, body: {}}};
vm.createContext(context);
vm.runInContext(extract('let menuFor = null', "$('themeMenu').onkeydown"), context);

const thanksgiving = trigger('Thanksgiving'), autumn = trigger('Autumn leaves');
context.themeMenu(thanksgiving, true);
assert.equal(thanksgiving.attrs['aria-expanded'], 'true');
menu.hidePopover();  // pressing on the other "…" light-dismisses the menu first
context.performance.now = () => 1400;
context.themeMenu(autumn, true);  // the toggle event for the close never arrives: merged into open -> open
listeners.toggle({newState: 'open'});
assert.equal(thanksgiving.attrs['aria-expanded'], 'false');  // its "…" hides again
assert.equal(autumn.attrs['aria-expanded'], 'true');
menu.hidePopover(); listeners.toggle({newState: 'closed'});  // Escape
assert.equal(autumn.attrs['aria-expanded'], 'false');
console.log('Theme menu: opening another "…" or Escape leaves no other trigger marked open.');
