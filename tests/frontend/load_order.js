// The page's scripts share one global scope and load in index.html's order.
// Code that runs while a file loads may use only what that file or an earlier
// one defines; functions may call into later files, since they run after all
// have loaded. This loads each script, in order, against a stand-in browser
// that accepts any property access or call, and fails on a name not yet
// defined. Run with: node tests/frontend/load_order.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..', '..');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const scripts = [...html.matchAll(/<script src="\/static\/([^"?]+)[^"]*"><\/script>/g)].map(m => m[1]);
const ours = fs.readdirSync(path.join(root, 'static')).filter(n => n.endsWith('.js') && !n.endsWith('.min.js'));
assert.deepEqual([...scripts].filter(n => !n.endsWith('.min.js')).sort(), ours.sort(),
  'index.html loads every static/*.js file once');
assert.equal(scripts.at(-1), 'app.js', 'app.js, which starts the page, loads last');

// Anything: callable, constructible, every property another Anything. Its
// `then` never calls back, so promise chains built at load never settle.
function anything() {
  const target = function () {};
  return new Proxy(target, {
    get(_, key) {
      if (key === 'then') return () => anything();
      if (key === Symbol.toPrimitive) return hint => (hint === 'number' ? 0 : '');
      if (key === Symbol.iterator) return function* () {};
      if (key === 'length') return 0;
      return anything();
    },
    set: () => true,
    apply: () => anything(),
    construct: () => anything(),
    has: () => true,
  });
}
const never = () => new Promise(() => {});
const storage = { getItem: () => null, setItem() {}, removeItem() {} };
const context = vm.createContext({
  console, URL, URLSearchParams, AbortController, DOMException, Intl, Date, Math, JSON,
  document: anything(), navigator: anything(), location: anything(), history: anything(),
  localStorage: storage, sessionStorage: storage, Chart: anything(),
  fetch: never, setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  requestAnimationFrame: () => 0, cancelAnimationFrame() {}, queueMicrotask() {},
  matchMedia: () => anything(), getComputedStyle: () => anything(),
  ResizeObserver: anything(), MutationObserver: anything(), IntersectionObserver: anything(),
  addEventListener() {}, removeEventListener() {}, performance: { now: () => 0 },
});
context.window = context.self = context.globalThis = context;

for (const name of scripts.filter(n => !n.endsWith('.min.js'))) {
  const source = fs.readFileSync(path.join(root, 'static', name), 'utf8');
  try {
    vm.runInContext(source, context, { filename: name });
  } catch (error) {
    assert.fail(`${name} failed while loading (does it use something a later file defines?): ${error.stack}`);
  }
}
console.log(`ok: ${scripts.length} scripts load in order`);
