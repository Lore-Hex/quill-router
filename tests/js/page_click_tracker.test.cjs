const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.join(__dirname, '../..');
const dashboard = fs.readFileSync(path.join(root, 'src/trusted_router/static/dashboard.js'), 'utf8');
const tracker = dashboard.slice(dashboard.indexOf('const CLICKABLE'), dashboard.indexOf('function trackEngagedLanding()'));

// A fake element sits inside the selectors it lists; closest() answers from that list.
function element(inside, {tag = 'BUTTON', href, label = null, text = '', attributes = [], track = null} = {}) {
 const node = href === undefined ? {} : new Anchor(href);
 node.tagName = tag;
 node.textContent = text;
 node.getAttribute = name => ({'aria-label': label, 'data-track-element': track})[name] ?? null;
 node.getAttributeNames = () => [...attributes, ...(label === null ? [] : ['aria-label'])];
 node.closest = selector => selector.split(',').some(part => inside.includes(part.trim())) ? node : null;
 return node;
}
class Anchor {
 constructor(href) {this.href = href;}
}

function setup() {
 const sent = [];
 const context = vm.createContext({
  HTMLAnchorElement: Anchor, URL,
  location: {href: 'https://trustedrouter.com/compare/models/a/vs/b', origin: 'https://trustedrouter.com', pathname: '/compare/models/a/vs/b'},
  fetch: (url, options) => {sent.push({url, ...JSON.parse(options.body)}); return Promise.resolve();},
 });
 vm.runInContext(tracker, context);
 return {sent, click: target => vm.runInContext('trackPageClick', context)(target)};
}
const CLICKABLE = "a[href]";

test('header sign-in, same-site links and outside links send labels and destinations only', () => {
 const {sent, click} = setup();
 click(element(['button', '.public-hero', 'main', '[data-action="open-signin"]']));
 click(element([CLICKABLE, 'main'], {tag: 'A', href: 'https://trustedrouter.com/pricing?plan=x#top'}));
 click(element([CLICKABLE, '.site-footer'], {tag: 'A', href: 'https://github.com/trustedrouter/x'}));
 click(element([CLICKABLE, '.trnav'], {tag: 'A', href: '/compare/models/a/vs/b#table'}));
 // The header's own "Sign in" button and menu item report apart from the sign-up openers.
 click(element(['button', '.trnav', '[data-action="open-signin"]', '[data-header-signin]']));
 click(element(['button', '.trnav', '[data-action="open-signin"]']));
 assert.deepEqual(sent.map(({event, click}) => ({event, ...click})), [
  {event: 'page.clicked', section: 'header', kind: 'sign_in'},
  {event: 'page.clicked', section: 'body', kind: 'link', destination_path: '/pricing'},
  {event: 'page.clicked', section: 'footer', kind: 'outside_link', destination_host: 'github.com'},
  {event: 'page.clicked', section: 'site_menu', kind: 'same_page'},
  {event: 'page.clicked', section: 'site_menu', kind: 'sign_in_returning'},
  {event: 'page.clicked', section: 'site_menu', kind: 'sign_in'},
 ]);
 assert.ok(sent.every(body => body.url === '/analytics/events'));
});

test('copy buttons, FAQ toggles and mail links get a kind without any address', () => {
 const {sent, click} = setup();
 click(element(['button', 'main'], {label: 'Copy code'}));
 click(element(['button', 'main'], {text: ' Copy prompt '}));
 click(element(['button', 'main'], {label: 'JSON', attributes: ['data-copy-prompt-target']}));
 click(element(['button', 'main', '[data-action="copy-code"]']));
 click(element(['button', 'main'], {text: 'Company', attributes: ['data-tab']}));
 click(element(['summary', 'main'], {tag: 'SUMMARY'}));
 click(element([CLICKABLE, 'main'], {tag: 'A', href: 'mailto:sales@example.com'}));
 assert.deepEqual(sent.map(({click}) => click), [
  {section: 'body', kind: 'copy'}, {section: 'body', kind: 'copy'}, {section: 'body', kind: 'copy'},
  {section: 'body', kind: 'copy'}, {section: 'body', kind: 'button'},
  {section: 'body', kind: 'expand'}, {section: 'body', kind: 'outside_link'},
 ]);
 assert.ok(sent.every(body => !JSON.stringify(body).includes('Copy')));
});

test('dialogs, plain text and clicks past the per-page cap send nothing', () => {
 const {sent, click} = setup();
 click(element(['button', 'dialog', 'main']));
 click(element(['main'], {tag: 'P'}));
 assert.equal(sent.length, 0);
 for (let index = 0; index < 40; index += 1) click(element(['button', 'main']));
 assert.equal(sent.length, 30);
});

test('named model page controls send their name, and only a name from the fixed list', () => {
 const {sent, click} = setup();
 const named = '[data-track-element]';
 click(element(['button', 'main', '[data-action="open-signin"]', named], {track: 'closing'}));
 click(element([named, 'main'], {tag: 'TR', track: 'provider_details'}));
 click(element(['button', 'main', named], {track: 'someone@example.com'}));
 click(element([CLICKABLE, 'main', named], {tag: 'A', href: '/pricing', track: 'provider_details'}));
 assert.deepEqual(sent.map(({click}) => click), [
  {section: 'body', kind: 'sign_in', element: 'closing'},
  {section: 'body', kind: 'button', element: 'provider_details'},
  {section: 'body', kind: 'button'},
  {section: 'body', kind: 'link', destination_path: '/pricing'},
 ]);
});
