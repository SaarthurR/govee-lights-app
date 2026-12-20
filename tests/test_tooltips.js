// Exercise the shared popover with touch, keyboard and mouse input.
const assert = require('node:assert/strict');
const html = require('node:fs').readFileSync(__dirname + '/../index.html', 'utf8');
function element(id) {
  return {
    id, style:{}, classList:{add(){}, remove(){}}, closest(){}, append(){},
    querySelector(){ return {cloneNode(){}}; },
    addEventListener(type, fn){ this[type] = fn; },
    setAttribute(k,v){ this[k] = v; }, getAttribute(){ return id + 'Desc'; },
    getBoundingClientRect(){ return {left:350, top:750, bottom:774}; },
    matches(){ return true; },
  };
}
const buttons = [element('allInfo'), element('amountInfo')];
const note = Object.assign(element('allNote'), {
  offsetWidth:248, offsetHeight:80,
  showPopover(){ this.open = true; },
  hidePopover(){ if (this.open) this.beforetoggle({newState:'closed'}); this.open = false; },
});
const document = Object.assign(element(), {body:element(), querySelectorAll:()=>buttons});
require('node:vm').runInNewContext(html.slice(html.indexOf('const allInfo ='), html.indexOf('let shownColors')), {
  document, window:element(), innerWidth:390, innerHeight:844,
  $:id => ({allInfo:buttons[0], allNote:note}[id] || {textContent:id}),
});
function tap(b) {
  b.pointerdown({pointerType:'touch'});
  b.click({detail:1, preventDefault(){}});
}
const [all, amount] = buttons;
tap(amount);
assert.equal(note.textContent, 'amountInfoDesc');
assert.equal(note.style.left, '130px');
assert.equal(note.style.top, '670px');
tap(amount);
assert.equal(note.open, false);
all.pointerenter({pointerType:'mouse'});
assert.equal(all['aria-expanded'], true);
amount.focus();
assert.equal(all['aria-expanded'], false);
assert.equal(amount['aria-expanded'], true);
amount.blur();
assert.equal(note.open, false);
