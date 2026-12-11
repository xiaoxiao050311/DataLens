const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const code = fs.readFileSync(path.join(__dirname, '../src/sql_agent/static/js/core/spa-route.js'), 'utf8');
const modulePromise = import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'));
const home = 'http://127.0.0.1:8010/';
const plainClick = { button: 0 };
const anchor = (attrs) => ({
  getAttribute: (name) => Object.hasOwn(attrs, name) ? attrs[name] : null,
  hasAttribute: (name) => Object.hasOwn(attrs, name),
});

for (const [route, page] of [['/', 'workspace'], ['/sources', 'sources'], ['/evaluation', 'evaluation'], ['/settings', 'settings']]) {
  test('recognize ' + route, async () => {
    const { parseAppRoute } = await modulePromise;
    assert.deepEqual(parseAppRoute(route, home), {page, pathname: route, search: '', hash: '', href: route});
  });
}

test('preserve workspace deep links exactly', async () => {
  const { parseAppRoute } = await modulePromise;
  for (const href of ['/?new=1#analysis', '/?session=a%2Fb#analysis', '/?source=x%20y#analysis', '/?prompt=a%26b#analysis']) {
    assert.equal(parseAppRoute(href, home).href, href);
  }
});

test('resolve same-origin relative and absolute links', async () => {
  const { parseAppRoute } = await modulePromise;
  assert.equal(parseAppRoute('settings', home + 'sources').page, 'settings');
  assert.equal(parseAppRoute(home + 'evaluation', home).href, '/evaluation');
});

test('reject external, credentials, invalid and non-app URLs', async () => {
  const { parseAppRoute } = await modulePromise;
  for (const href of ['https://example.com/settings', 'http://127.0.0.1:8011/settings', 'http://user@127.0.0.1:8010/settings', 'javascript:alert(1)', 'mailto:a@b.test', '/api/sources', '/static/index.html', '/sources/', '/__proto__', 'http://[']) {
    assert.equal(parseAppRoute(href, home), null, href);
  }
});

test('intercept only eligible same-origin app anchors', async () => {
  const { getInternalNavigation } = await modulePromise;
  assert.equal(getInternalNavigation(plainClick, anchor({href: '/sources'}), home).page, 'sources');
  assert.equal(getInternalNavigation(plainClick, anchor({href: '/settings', target: '_SELF'}), home).page, 'settings');
});

test('preserve modified and already-handled clicks', async () => {
  const { getInternalNavigation } = await modulePromise;
  for (const event of [{button: 1}, {button: 2}, ...['ctrlKey', 'metaKey', 'shiftKey', 'altKey', 'defaultPrevented'].map(key => ({...plainClick, [key]: true}))]) {
    assert.equal(getInternalNavigation(event, anchor({href: '/settings'}), home), null);
  }
});

test('preserve explicit native navigation, downloads, targets and anchors', async () => {
  const { getInternalNavigation } = await modulePromise;
  for (const attrs of [{}, {href: ''}, {href: ' '}, {href: '#analysis'}, {href: '/settings', download: ''}, {href: '/settings', target: '_blank'}, {href: '/settings', target: 'other'}, {href: '/settings', 'aria-disabled': 'true'}, {href: '/settings', 'data-native-navigation': ''}, {href: '/api/sources'}]) {
    assert.equal(getInternalNavigation(plainClick, anchor(attrs), home), null, JSON.stringify(attrs));
  }
});
