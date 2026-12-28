const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.join(__dirname, '../..');
const dashboard = fs.readFileSync(path.join(root, 'src/trusted_router/static/dashboard.js'), 'utf8');
const auth = dashboard.slice(dashboard.indexOf('function hasSignedInHint()'), dashboard.indexOf('function init()'));
const homepage = fs.readFileSync(path.join(root, 'src/trusted_router/static/homepage/homepage.js'), 'utf8');
const cta = homepage.slice(homepage.indexOf('function trackHomepageCta('), homepage.indexOf("document.addEventListener('click',trackHomepageCta)"));
function setup(cookie) {
 const links = [];
 for (const name of ['top', 'migrate', 'closing']) {
  const html = fs.readFileSync(path.join(root, `src/trusted_router/templates/homepage/${name}.html`), 'utf8');
  for (const match of html.matchAll(/<a\b([^>]*href="\/console\/api-keys"[^>]*)>([^<]+)<\/a>/g)) {
   assert.match(match[1], /data-action="open-signin"/);
   const index = links.length;
   links.push({className: match[1].match(/class="([^"]+)"/)[1], textContent: match[2],
    hasAttribute: attribute => match[1].includes(attribute),
    replaceWith: replacement => {links[index] = replacement;}});
  }
 }
 const classes = links.map(a => a.className);
 const note = {style: {}, textContent: 'No card required.', matches: selector => selector.includes('.cta-note')};
 const context = vm.createContext({document: {cookie,
  querySelectorAll: selector => selector.includes('data-header-signin') ? [] : selector.includes('.cta-note') ? [note] : links,
  createElement: () => ({attrs: {}, setAttribute(name, value) {this.attrs[name] = value;}}),
 }});
 vm.runInContext(auth, context);
 vm.runInContext('applyAuthAwareChrome()', context);
 links.classes = classes;
 links.note = note;
 return links;
}
test('signed-out homepage keeps its API key links with a normal navigation fallback', () => {
 const links = setup('');
 assert.equal(links.length, 3);
 assert.deepEqual(links.map(a => a.textContent), ['Start building', 'Start building', 'Start building']);
 assert.equal(links.note.style.visibility, undefined);
});
test('returning visitors get API key links, retain button styles, and lose the visitor note', () => {
 const links = setup('other=1; tr_signed_in=1');
 assert.deepEqual(links.map(a => a.textContent), ['Get my API key', 'Get my API key', 'Get my API key']);
 links.forEach((a, index) => {
  assert.equal(a.href, '/console/api-keys');
  assert.equal(a.className, links.classes[index]);
  assert.match(a.className, /button/);
  assert.equal(a['data-action'], undefined);
  assert.equal(a.attrs['data-homepage-cta'], '');
 });
 assert.equal(links.note.style.visibility, 'hidden');
});
test('delegated homepage analytics survives auth-aware replacement and excludes header sign-in', () => {
 const links = setup('tr_signed_in=1');
 const sent = [];
 const context = vm.createContext({track: (...args) => sent.push(args)});
 vm.runInContext(cta, context);
 links.forEach((link, index) => {
  link.closest = selector => selector === '#get-started' ? index === 2 : selector === '#migrate' ? index === 1 : null;
  context.event = {target: {closest: () => link.className.includes('button-primary') && !link.className.includes('signin') ? link : null}};
  vm.runInContext('trackHomepageCta(event)', context);
 });
 assert.equal(sent.length, 3);
 assert.deepEqual(sent.map(args => args[1].module), ['hero', 'migration', 'closing']);
 assert.deepEqual(sent.map(args => args[0]), ['home.cta_clicked.hero', 'home.cta_clicked.migration', 'home.cta_clicked.closing']);
});
