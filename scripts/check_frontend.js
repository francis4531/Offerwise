#!/usr/bin/env node
/*
 * Push-time guard against the Babel white-screen class of regression.
 *
 *   1. static/app.html must PIN @babel/standalone to an exact version. The
 *      unpinned CDN URL is precisely what let Babel jump to v8 and white-screen
 *      prod (the compiled JSX gained an injected `import`). This fails the build
 *      if the pin is ever removed.
 *   2. The inline JSX must compile cleanly under the classic runtime (which is
 *      what the pinned Babel uses) — catches a syntax error before it ships.
 *
 * Pairs with scripts/smoke_test.py: this catches code-side breaks at push time;
 * the scheduled smoke catches external/runtime breaks against live prod.
 */
const fs = require('fs');
const path = require('path');

const appHtml = fs.readFileSync(path.join(__dirname, '..', 'static', 'app.html'), 'utf8');
let failed = false;
const fail = (m) => { console.error('  \u2717 ' + m); failed = true; };
const ok = (m) => console.log('  \u2713 ' + m);

// 1) Babel must be pinned to an exact version.
const pinned = /unpkg\.com\/@babel\/standalone@\d+\.\d+\.\d+\/babel\.min\.js/.test(appHtml);
const unpinned = /unpkg\.com\/@babel\/standalone\/babel\.min\.js/.test(appHtml);
if (unpinned || !pinned) {
  fail('@babel/standalone is NOT pinned to an exact version in static/app.html ' +
       '(an unpinned CDN URL caused the Babel-8 white-screen).');
} else {
  ok('@babel/standalone pinned to ' + appHtml.match(/@babel\/standalone@(\d+\.\d+\.\d+)/)[1]);
}

// 2) Inline JSX must compile cleanly (classic runtime = no injected import).
const m = appHtml.match(/<script type="text\/babel">([\s\S]*?)<\/script>/);
if (!m) {
  fail('no <script type="text/babel"> block found in static/app.html');
} else {
  try {
    const babel = require('@babel/core');
    const out = babel.transformSync(m[1], {
      presets: [['@babel/preset-react', { runtime: 'classic' }]],
      filename: 'app.jsx',
      compact: false,
    }).code;
    if (/from\s+["']react\/jsx-runtime/.test(out)) {
      fail('compiled output injects a react/jsx-runtime import — would white-screen as a classic script.');
    } else {
      ok('inline JSX compiles cleanly (classic runtime, no injected import).');
    }
  } catch (e) {
    fail('inline JSX failed to compile: ' + String(e.message || e).split('\n')[0]);
  }
}

// 3) House style: no em/en dashes in user-facing frontend files.
//    Scans static/*.html, static/*.js, static/js/*.js and templates/*.html with
//    comments stripped (<!-- -->, /* */, // line comments) and console.* lines
//    ignored. Admin pages, debug, mockups, roadmap and persona-matrix are out of
//    scope. PENDING_SWEEP lists files that have not been cleaned yet; they are
//    reported but do not fail the build. Remove a file from the list once it is
//    clean so it is guarded from then on. test_frontend_house_style.py reads
//    this same list so pytest enforces the identical rule.
const PENDING_SWEEP = [
  'static/about.html', 'static/access_request.html', 'static/agent-briefing.html',
  'static/agent-landing.html', 'static/agent-onboarding.html', 'static/agent-portal.html',
  'static/agent-report.html', 'static/api-docs.html', 'static/api-pricing.html',
  'static/checkout-config.html', 'static/checkout-simple.html', 'static/checkout.html',
  'static/combo-matrix.html', 'static/comparison.html', 'static/contact.html',
  'static/contractor-onboarding.html', 'static/contractor-portal.html', 'static/data-deletion.html',
  'static/diagnostic.html', 'static/disclaimer.html', 'static/enterprise.html',
  'static/exit-feedback.js', 'static/for-agents.html', 'static/for-appraisers.html',
  'static/for-contractors.html', 'static/for-inspectors.html', 'static/for-insurance.html',
  'static/for-lenders.html', 'static/for-title-companies.html', 'static/free-tools.html',
  'static/hero-options.html', 'static/homepage-agent-b.html', 'static/homepage-agent-c.html',
  'static/homepage-concept-c.html', 'static/house-hunt-game.html', 'static/index-v2.html',
  'static/inspector-onboarding.html', 'static/inspector-portal.html', 'static/inspector-report.html',
  'static/internachi.html', 'static/investors.html', 'static/login.html', 'static/logout.html',
  'static/methodology.html', 'static/payment-cancel.html', 'static/payment-success.html',
  'static/post-close-survey.html', 'static/privacy.html', 'static/report-ui-options.html',
  'static/reset-password.html', 'static/sample-analysis.html', 'static/settings.html',
  'static/settings_new.html', 'static/settings_old_backup.html', 'static/terms.html',
  'static/truth-check.html', 'static/unsubscribe.html', 'static/zillow-landing.html',
  'templates/risk_share.html', 'templates/shared_opinion_expired.html',
];
const DASH_RE = /\u2014|\u2013|\\u2014|\\u2013|&mdash;|&ndash;/;
const EXCLUDE_RE = /^static\/(admin[^/]*\.html|debug\.html|[^/]*mockup[^/]*|[^/]*roadmap[^/]*|persona-matrix\.html)$/;

function stripComments(src) {
  const blank = (m) => m.replace(/[^\n]/g, ' ');
  src = src.replace(/<!--[\s\S]*?-->/g, blank).replace(/\/\*[\s\S]*?\*\//g, blank);
  return src.split('\n').map((line) => {
    let idx = 0;
    for (;;) {
      const k = line.indexOf('//', idx);
      if (k < 0) return line;
      const before = line.slice(0, k);
      const atStart = k === 0 || before[k - 1] === ' ' || before[k - 1] === '\t';
      const balanced = ['"', "'", '`'].every((q) => (before.split(q).length - 1) % 2 === 0);
      if (atStart && balanced) return before + ' '.repeat(line.length - k);
      idx = k + 2;
    }
  }).join('\n');
}

function houseStyleFiles() {
  const root = path.join(__dirname, '..');
  const list = [];
  const add = (dir, re) => {
    const d = path.join(root, dir);
    if (!fs.existsSync(d)) return;
    fs.readdirSync(d).forEach((f) => { if (re.test(f)) list.push(dir + '/' + f); });
  };
  add('static', /\.(html|js)$/);
  add('static/js', /\.js$/);
  add('templates', /\.html$/);
  return list.filter((f) => !EXCLUDE_RE.test(f)).sort();
}

function dashViolations(rel) {
  const src = fs.readFileSync(path.join(__dirname, '..', rel), 'utf8');
  const out = [];
  stripComments(src).split('\n').forEach((line, i) => {
    if (/^\s*console\./.test(line)) return;
    if (DASH_RE.test(line)) out.push((i + 1) + ': ' + line.trim().slice(0, 120));
  });
  return out;
}

{
  let dashFailed = 0, pending = 0;
  houseStyleFiles().forEach((rel) => {
    const v = dashViolations(rel);
    if (!v.length) return;
    if (PENDING_SWEEP.indexOf(rel) !== -1) { pending += v.length; return; }
    dashFailed += v.length;
    fail('house style: em/en dash in user-facing copy of ' + rel + ' (' + v.length + '):');
    v.slice(0, 8).forEach((x) => console.error('      ' + x));
  });
  if (!dashFailed) ok('house style: no em/en dashes outside comments in guarded frontend files' +
                     (pending ? ' (' + pending + ' pending in PENDING_SWEEP files)' : ''));
}

if (failed) {
  console.error('\u2717 frontend check FAILED');
  process.exit(1);
}
console.log('\u2713 frontend check passed');
