import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

// Load the actual helper functions from app.js without running the browser UI.
const here = dirname(fileURLToPath(import.meta.url));
const source = readFileSync(join(here, '..', 'js', 'app.js'), 'utf8');
const start = source.indexOf('function esc(value)');
const end = source.indexOf('function formatAge(ts)');
assert.ok(start !== -1 && end > start, 'escaping helpers must exist in app.js');

const helpersSource = source.slice(start, end);
const elements = new Map();
const context = vm.createContext({
  URL,
  document: {
    getElementById(id) {
      return elements.get(id) || null;
    },
  },
});
vm.runInContext(helpersSource, context);
const { esc, safeHypothesis, safeUrl, setEl } = context;

test('esc escapes HTML special characters', () => {
  assert.equal(esc(`<script>alert("x")</script> & 'quoted'`),
    '&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; &#39;quoted&#39;');
});

test('esc handles empty and non-string values', () => {
  assert.equal(esc(null), '');
  assert.equal(esc(undefined), '');
  assert.equal(esc(0), '0');
  assert.equal(esc(false), 'false');
});

test('esc removes raw tags and event handlers', () => {
  const out = esc('<img src=x onerror="alert(1)">');
  assert.equal(out, '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;');
  assert.ok(!out.includes('<img'));
});

test('safeHypothesis keeps only emphasis and line-break tags', () => {
  const out = safeHypothesis(
    'Pod <strong>backend-1</strong> <b>failed</b><br/><script>alert(1)</script>'
  );
  assert.ok(out.includes('<strong>backend-1</strong>'));
  assert.ok(out.includes('<b>failed</b>'));
  assert.ok(out.includes('<br>'));
  assert.ok(!out.includes('<script>'));
  assert.ok(out.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));
});

test('safeHypothesis blocks injected attributes and tags', () => {
  const out = safeHypothesis('<img src=x onerror=alert(1)><strong onclick="evil()">x</strong>');
  assert.ok(!out.includes('<img'));
  assert.ok(!out.includes('<strong onclick='));
  assert.ok(out.startsWith('&lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(out.includes('&lt;strong onclick=&quot;evil()&quot;&gt;'));
});

test('safeUrl allows http and https links', () => {
  assert.equal(safeUrl('https://github.com/org/repo/pull/1'),
    'https://github.com/org/repo/pull/1');
  assert.equal(safeUrl('http://example.com/path'), 'http://example.com/path');
});

test('safeUrl blocks script and data URLs', () => {
  assert.equal(safeUrl('javascript:alert(1)'), '#');
  assert.equal(safeUrl('JaVaScRiPt:alert(1)'), '#');
  assert.equal(safeUrl('data:text/html,<script>alert(1)</script>'), '#');
  assert.equal(safeUrl('vbscript:msgbox(1)'), '#');
});

test('safeUrl rejects invalid URLs', () => {
  assert.equal(safeUrl(''), '#');
  assert.equal(safeUrl(null), '#');
  assert.equal(safeUrl(undefined), '#');
  assert.equal(safeUrl('not a url'), '#');
});

test('safeUrl escapes special characters in allowed URLs', () => {
  const out = safeUrl('https://example.com/?q="<script>alert(1)</script>"');
  assert.ok(!out.includes('<script>'));
  assert.ok(!out.includes('"'));
  assert.ok(out.includes('%3Cscript%3E'));
});

test('setEl writes text, not HTML', () => {
  const el = { innerHTML: 'original', textContent: 'original' };
  elements.set('probe', el);
  setEl('probe', '<img src=x onerror=alert(1)>');
  assert.equal(el.textContent, '<img src=x onerror=alert(1)>');
  assert.equal(el.innerHTML, 'original');
});

test('setEl ignores missing elements and renders null safely', () => {
  setEl('missing', 'value');
  const el = { innerHTML: '', textContent: '' };
  elements.set('probe-null', el);
  setEl('probe-null', null);
  assert.equal(el.textContent, '');
  assert.equal(el.innerHTML, '');
});
