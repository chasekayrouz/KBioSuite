'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const {EXAMPLES, ROOT, STATIC, loadPage, parseDocument} = require('../../kblast/local/page_harness.cjs');

const database = EXAMPLES.responses.library.body.items.find(i => i.role === 'database');
const query = EXAMPLES.responses.library.body.items.find(i => i.role === 'query');
const git = (...args) => execFileSync('git', args, {cwd: ROOT, encoding: 'utf8'}).trim();
const find = (page, selector) => {
  const node = page.document.querySelector(selector);
  assert.ok(node, selector);
  return node;
};
function defaultFields(page, id, level) {
  const rows = Array.from(page.$(id + '-fields').children);
  assert.deepEqual(rows.map(row => row.querySelector('.mono').textContent.trim()), EXAMPLES.definitions.export_defaults[level]);
}
async function inputs(page) {
  await page.click('lb-query-kind-paste');
  await page.type('lb-query-paste', '>query\nMAT');
  await page.click('lb-subject-kind-saved');
  await page.choose('lb-subject-saved', database.id);
}
async function resultPage(options = {}, mode = 'alignments') {
  const page = await loadPage(options);
  await page.openLocal();
  await inputs(page);
  await page.click('lb-mode-' + mode);
  await page.click('lb-run');
  await page.finish();
  assert.equal(page.shown('lb-panel-results'), true);
  return page;
}

test('the NCBI controller matches HEAD and every pre-existing DOM id occurs once', () => {
  assert.equal(git('hash-object', 'src/kblast/static/app.js'), git('rev-parse', 'HEAD:src/kblast/static/app.js'));
  const old = git('show', 'HEAD:src/kblast/static/index.html');
  const html = fs.readFileSync(path.join(STATIC, 'index.html'), 'utf8');
  const doc = parseDocument(html);
  const originalIds = `
    key-status history-button residue-count sequence import-button example-button file-input
    top-n flank email input-error input-warnings run-button cancel-button resume-button
    open-ncbi copy-query use-rid result-subtitle export-all hit-count occurrence-count
    context-count run-status run-status-label run-id run-message blast-lifecycle rid-provenance
    progress-line run-error waiting-recovery waiting-open-ncbi recovery switch-rid
    resume-original-rid tab-hits tab-hit-count tab-occurrences tab-occurrence-count tab-contexts
    tab-context-count panel-hits hits-content panel-occurrences occurrences-content
    panel-contexts selection-label export-selected contexts-content toast history-dialog
    close-history history-content data-directory rid-dialog rid-dialog-title rid-dialog-scope
    close-rid rid-form existing-rid rid-source rid-error adopt-rid
  `.trim().split(/\s+/);
  for (const id of originalIds) assert.equal(doc.querySelectorAll('#' + id).length, 1, id);
  const before = old.match(/<main>([\s\S]*?)<\/main>/)[1];
  if (!before.includes('id="ncbi-workspace"')) assert.ok(html.includes(before.trim()), 'original NCBI panel markup');
  assert.equal(doc.querySelector('.tabs').getAttribute('aria-label'), 'Preview stages');
  const ids = doc.querySelectorAll('[id]').map(e => e.id);
  assert.equal(new Set(ids).size, ids.length);
});

test('workspace and sub-tab keyboard navigation preserve both drafts and isolate activity and commands', async () => {
  const p = await loadPage({toolchain: 'unchecked'});
  assert.equal(p.document.title, 'Kblast · Gene neighborhoods');
  assert.ok(p.localCalls().every(r => r.url === '/api/local/status'));
  await p.type('sequence', '>ncbi\nMAT');
  await p.key('workspace-tab-ncbi', 'End');
  assert.equal(p.document.activeElement.id, 'workspace-tab-local');
  await p.finish();
  assert.equal(p.document.title, 'Kblast · Local BLAST');
  assert.equal(p.shown('history-button'), false);
  assert.equal(p.shown('lb-settings-button'), true);
  assert.equal(p.mock.calls('toolchain/check').length, 1);
  await inputs(p);
  await p.key('lb-tab-search', 'ArrowRight');
  assert.equal(p.shown('lb-panel-library'), true);
  await p.key('lb-tab-library', 'Enter', {metaKey: true});
  await p.key('lb-tab-library', 'Home');
  await p.key('workspace-tab-local', 'Home');
  await p.key('sequence', 'Enter', {metaKey: true});
  assert.equal(p.mock.calls('search').length, 0);
  assert.equal(p.$('sequence').value, '>ncbi\nMAT');
  await p.openLocal();
  assert.equal(p.$('lb-query-paste').value, '>query\nMAT');
  await p.key('lb-query-paste', 'Enter', {metaKey: true});
  assert.equal(p.mock.calls('search').length, 1);
  assert.equal(p.$('lb-form').disabled, true);
  await p.click('workspace-tab-ncbi');
  assert.equal(p.$('workspace-tab-local').querySelector('i').hidden, false);
  assert.equal(p.mock.calls('cancel').length, 0);
  assert.equal(p.ncbiCalls().filter(r => r.method === 'POST').length, 0);
  assert.deepEqual(p.mock.state.unauthenticated, []);
});

test('incompatible saved choices clear on program change, with supported settings and basic values preserved', async () => {
  const p = await loadPage();
  await p.openLocal(); await inputs(p);
  await p.type('lb-evalue', '1e-4');
  await p.click('lb-program-tblastn');
  assert.equal(p.$('lb-evalue').value, '1e-4');
  assert.equal(p.$('lb-subject-saved').value, '');
  assert.equal(p.$('lb-run').disabled, true);
  assert.match(p.text('lb-announce'), /database selection cleared/);
  await p.click('lb-program-blastn');
  assert.ok(p.document.getElementById('lb-setting-reward'));
  assert.equal(p.document.getElementById('lb-setting-matrix'), null);
});

test('a name collision and a held result each require consent for the matching retry', async () => {
  const p = await resultPage();
  await p.click('lb-tab-search');
  await p.click('lb-query-save');
  await p.type('lb-query-save-name', query.name);
  await p.click('lb-run');
  assert.equal(p.document.activeElement.id, 'lb-confirm-safe');
  assert.match(p.text('lb-confirm-title'), /Replace/);
  await p.click('lb-confirm-go');
  assert.match(p.text('lb-confirm-title'), /Replace result/);
  assert.equal(p.mock.last('search').body.query.save.replacing, query.id);
  await p.click('lb-confirm-safe');
  assert.equal(p.mock.state.operation, null);
  const oldResult = p.mock.state.result.id;
  await p.click('lb-run'); await p.click('lb-confirm-go'); await p.click('lb-confirm-go');
  assert.equal(p.mock.last('search').body.discard_current, true);
  await p.finish();
  assert.notEqual(p.mock.state.result.id, oldResult);
  await p.click('lb-dismiss'); await p.escape('lb-confirm-dialog');
  assert.equal(p.mock.calls('result/dismiss').length, 0);
  await p.click('lb-dismiss'); await p.click('lb-confirm-go'); await p.finish();
  assert.equal(p.$('lb-tab-results').disabled, true);
  assert.equal(p.shown('lb-panel-search'), true);
});

test('409 busy preserves the draft and cancellation targets the operation reported by status', async () => {
  const p = await loadPage();
  await p.openLocal(); await inputs(p);
  p.mock.handle('POST', 'library/refresh');
  await p.click('lb-run');
  assert.match(p.text('lb-run-error'), /Refreshing Library/);
  const id = p.mock.state.operation.id;
  await p.key('lb-tab-search', '.', {metaKey: true});
  assert.equal(p.mock.last('cancel').body.operation_id, id);
  assert.equal(p.$('lb-cancel').disabled, true);
  await p.finish();
  assert.equal(p.text('lb-status-text'), 'Operation cancelled.');
  assert.equal(p.$('lb-query-paste').value, '>query\nMAT');
});

test('failed foreground searches reveal the error without moving the NCBI workspace', async () => {
  const p = await loadPage();
  let scrolls = 0;
  p.$('lb-alert').scrollIntoView = options => { assert.equal(options.block, 'start'); scrolls++; };
  await p.openLocal(); await inputs(p);
  await p.click('lb-tab-library'); await p.click(find(p, '[data-item="' + database.id + '"]'));
  await p.click('lb-item-use');
  assert.equal(p.shown('toast'), true);
  await p.click('lb-run');
  assert.equal(p.shown('toast'), false);
  await p.finish({fail: 'Check the query file.'});
  assert.equal(scrolls, 1);
  assert.equal(p.text('lb-alert-message'), 'Check the query file.');
  await p.click('lb-run'); await p.click('workspace-tab-ncbi');
  await p.finish({fail: 'Check the subject file.'});
  assert.equal(scrolls, 1);
});

test('result pages, row keys, no-hit queries, lazy HSPs, sorting and off-page export scope', async () => {
  const p = await resultPage({desktop: false}, 'overview');
  assert.equal(p.$('lb-hit-rows').children.length, 50);
  assert.equal(p.mock.calls('result/alignment').length, 0);
  const stops = () => Array.from(p.$('lb-hit-rows').children).filter(tr => tr.tabIndex === 0).map(tr => tr.dataset.hit);
  assert.deepEqual(stops(), ['1'], 'the table is one Tab stop');
  await p.key(find(p, 'tr[data-hit="1"]'), 'End');
  assert.deepEqual([stops(), p.document.activeElement.dataset.hit], [['50'], '50']);
  await p.key(find(p, 'tr[data-hit="50"]'), 'Home');
  const row = find(p, 'tr[data-hit="15"]');
  await p.key(row, ' ');
  await p.key(row, 'Enter');
  await p.click('lb-hsp-next'); await p.click('lb-columns-next'); await p.click('lb-columns-next');
  assert.match(p.text('lb-alignment-columns'), /1,201–1,500 of 1,500/);
  assert.equal(p.mock.last('result/alignment').query.hsp, '1');
  await p.click('lb-hits-next');
  await p.key(find(p, 'tr[data-hit="51"]'), ' ');
  await p.click(find(p, '[data-sort=name]'));
  assert.equal(find(p, '[data-sort=name]').parentElement.getAttribute('aria-sort'), 'ascending');
  await p.type('lb-hit-filter', 'EXAMPLE'); await p.click('lb-hit-filter-apply');
  await p.type('lb-hit-filter', 'unfinished');
  await p.click('lb-export'); await p.click('lb-export-all'); await p.click('lb-export-selected');
  defaultFields(p, 'lb-export-options', 'hits');
  await p.click('lb-export-format-xml');
  assert.equal(p.shown('lb-export-scope'), false);
  await p.click('lb-export-format-tsv'); await p.click('lb-export-options-semantics-hsps');
  defaultFields(p, 'lb-export-options', 'hsps');
  await p.type('lb-export-typed-path', 'relative.tsv'); await p.click('lb-export-go');
  assert.match(p.text('lb-export-error'), /absolute/);
  await p.type('lb-export-typed-path', '/Volumes/Lab/existing.tsv'); await p.click('lb-export-go');
  assert.equal(p.mock.calls('result/export').length, 0);
  await p.click('lb-export-go');
  assert.deepEqual(p.mock.last('result/export').body.scope, {query_id: null, filter: 'EXAMPLE', selected: [15, 51]});
  assert.equal(p.mock.last('result/export').body.options.semantics, 'hsps');
  await p.finish();
  assert.equal(p.shown('toast'), false);
  assert.match(p.text('lb-status-text'), /Export/i);
  await p.click('lb-filter-clear'); await p.choose('lb-query-compact', 'kb2');
  assert.match(p.text('lb-hits-content'), /No reported subject hits/);
  assert.equal(p.shown('lb-alignment'), false);
});

test('joined headers stay literal and visible, and copied FASTA keeps the separator', async () => {
  const raw = '<img src=x onerror="window.pwned=1">\x01alias';
  const name = raw.replace('\x01', '␁');
  const p = await resultPage({afterResponse(url, body) {
    if (url.pathname.endsWith('/queries')) body.rows[0].name = raw;
    if (url.pathname.endsWith('/hits')) { body.query.name = raw; body.rows[2].subject_name = raw; }
    if (url.pathname.endsWith('/sequence')) body.name = raw;
    if (url.pathname.endsWith('/alignment')) body.hit_name = raw;
    if (url.pathname.endsWith('/subject')) {
      body.subject.name = raw;
      body.subject.provenance.originalHeader = raw;
    }
    if (body?.result?.details) body.result.details.backend_warnings = ['Test title advisory'];
  }}, 'overview');
  assert.match(name, /<img.*onerror/);
  assert.ok(p.text('lb-queries').includes(name));
  assert.ok(p.text('lb-hits-content').includes(name));
  assert.ok(p.text('lb-overview-plot').includes(name));
  assert.equal(p.$('lb-result-query-name').title, name);
  await p.click('lb-copy-query');
  assert.equal(p.clipboard.at(-1).split('\n')[0], '>' + raw);
  await p.click('lb-run-details');
  assert.match(p.text('lb-details-facts'), /BLAST\+ messagesTest title advisory/);
  await p.escape('lb-details-dialog');
  assert.equal(p.$('lb-result-summary').title, p.text('lb-result-summary'));
  await p.key(find(p, 'tr[data-hit="3"]'), 'Enter');
  assert.equal(p.$('lb-alignment-title').title, name);
  await p.key(find(p, 'tr[data-hit="3"]'), ' '); await p.click('lb-inspect');
  assert.ok(p.text('lb-inspect-body').includes(name));
  assert.equal(JSON.parse(p.text('lb-inspect-json')).subject.originalHeader, name);
  await p.click('lb-inspect-copy'); assert.ok(p.clipboard.at(-1).includes(raw));
  for (const id of ['local-workspace', 'lb-inspect-dialog']) {
    assert.equal(p.$(id).querySelector('img'), null);
    assert.ok(p.document.markupWrites.every(node => !p.$(id).contains(node)));
  }
  await p.escape('lb-inspect-dialog');
  assert.equal(p.document.activeElement.id, 'lb-inspect');
});

test('a stale hit reply cannot replace a newer query and a 410 drops the expired result', async () => {
  let delayed = false, release;
  const p = await resultPage({afterResponse: async url => {
    if (delayed && url.pathname.endsWith('/hits') && url.searchParams.get('query') === 'kb2') await new Promise(r => { release = r; });
  }});
  delayed = true;
  await p.click('lb-result-query-kb2'); await p.click('lb-result-query-kb3');
  assert.ok(release); release(); await p.settle();
  assert.equal(p.text('lb-result-query-name'), '3. ' + p.mock.state.hostile);
  p.mock.state.result = null;
  await p.click('lb-result-query-kb1');
  assert.equal(p.shown('lb-panel-search'), true);
  assert.equal(p.$('lb-tab-results').disabled, true);
  assert.match(p.text('lb-notice-text'), /dismissed or replaced/);
  assert.equal(p.text('lb-hits-content'), '');
});

test('Library create requires a molecule, supports name preview, rename, reuse, full FASTA and delete', async () => {
  const p = await loadPage({desktop: false, afterResponse(_, body) {
    if (body?.outcome?.kind === 'rebuild') body.outcome.item.backend_warnings = ['Database title advisory'];
  }});
  await p.openLocal(); await p.click('lb-tab-library'); await p.click('lb-library-create');
  await p.type('lb-create-name', 'New input');
  assert.equal(p.$('lb-create-submit').disabled, true);
  await p.click('lb-create-molecule-protein'); await p.click('lb-create-kind-paste'); await p.type('lb-create-paste', 'MAGT');
  await p.click('lb-create-preview'); await p.finish();
  assert.equal(p.$('lb-create-preview-names').children.length, EXAMPLES.status.preview_completed.outcome.preview.names.length);
  await p.click('lb-create-submit'); await p.finish();
  assert.equal(p.text('lb-item-name'), 'New input');
  const id = p.mock.state.outcome.item.id;
  await p.click('lb-item-rename'); await p.type('lb-rename-name', query.name); await p.click('lb-rename-submit');
  assert.equal(p.shown('lb-rename-dialog'), true);
  assert.match(p.text('lb-rename-error'), /another name/);
  await p.type('lb-rename-name', 'Renamed input'); await p.click('lb-rename-submit'); await p.finish();
  assert.equal(p.text('lb-item-name'), 'Renamed input');
  await p.click('lb-item-use');
  assert.equal(p.$('lb-query-saved').value, id);
  await p.click('lb-tab-library'); await p.click(find(p, '[data-item="' + database.id + '"]'));
  await p.click(find(p, '[data-sequence=kb7]'));
  assert.match(p.text('lb-sequence-truncated'), /10,000/);
  await p.click('lb-sequence-copy'); assert.equal(p.clipboard.at(-1).split('\n')[1].length, 12000);
  await p.click('lb-item-rebuild'); assert.equal(p.mock.state.operation.kind, 'rebuild'); await p.finish();
  assert.match(p.text('lb-item-messages-text'), /Database title advisory/);
  await p.click('lb-item-messages-close');
  assert.equal(p.shown('lb-item-messages'), false);
  await p.click(find(p, '[data-item="' + id + '"]')); await p.click('lb-item-delete');
  await p.click('lb-confirm-safe');
  assert.ok(p.mock.state.items.some(i => i.id === id));
  await p.click('lb-item-delete'); await p.click('lb-confirm-go'); await p.finish();
  assert.ok(p.mock.state.items.every(i => i.id !== id));
  assert.equal(p.$('lb-query-saved').value, '');
});

test('a saved database pinned by a result stays inspectable and becomes mutable after dismissal', async () => {
  const p = await resultPage();
  await p.click('lb-tab-library'); await p.click(find(p, '[data-item="' + database.id + '"]'));
  assert.equal(p.$('lb-item-rebuild').disabled, true);
  assert.equal(p.$('lb-item-delete').disabled, true);
  assert.equal(p.$('lb-item-rename').disabled, false);
  assert.equal(p.shown('lb-item-lock'), true);
  await p.click('lb-settings-button');
  assert.equal(p.$('lb-tools-check').disabled, true);
  assert.match(p.text('lb-tools-locked'), /Dismiss the current result/);
  await p.escape('lb-settings-dialog'); await p.click('lb-tab-results');
  await p.click('lb-dismiss'); await p.click('lb-confirm-go'); await p.finish();
  await p.click('lb-tab-library');
  assert.equal(p.$('lb-item-delete').disabled, false);
});

test('settings use the explicit folder picker, persist defaults and show each tool', async () => {
  const p = await loadPage({desktop: false, toolchain: 'missing'});
  await p.openLocal(); await p.click('lb-settings-button');
  assert.equal(p.$('lb-tools').children.length, 8);
  await p.type('lb-pref-threads', '4', 'change');
  await p.type('lb-pref-protein-delimiter', ' / ');
  await p.escape('lb-settings-dialog'); await p.click('lb-settings-button');
  await p.advance(410);
  assert.equal(p.mock.state.prefs.protein_template.delimiter, ' / ');
  assert.equal(p.mock.state.prefs.threads, 4);
  await p.type('lb-tools-typed-path', '/Volumes/Lab/tools/bin'); await p.click('lb-tools-typed-apply');
  assert.equal(p.mock.last('toolchain/folder').body.path, '/Volumes/Lab/tools/bin');
  await p.finish(); assert.match(p.text('lb-tools-source'), /tools\/bin/);
  await p.escape('lb-settings-dialog');
  assert.equal(p.$('lb-threads').value, '4');
});

test('browser CSV-only checks its destination before a result exists, then keeps the completion without a Results tab', async () => {
  const p = await loadPage({desktop: false, afterResponse(_, body) {
    if (body?.outcome?.csv) body.outcome.csv.backend_warnings = ['A title advisory', 'Second line'];
  }});
  await p.openLocal(); await inputs(p); await p.click('lb-mode-csv');
  defaultFields(p, 'lb-csv', 'hits');
  await p.click('lb-csv-semantics-hsps'); defaultFields(p, 'lb-csv', 'hsps');
  assert.equal(p.shown('lb-csv-messages'), false);
  assert.equal(p.$('lb-run').disabled, true);
  await p.type('lb-csv-typed-path', '/Volumes/Lab/results.csv'); await p.click('lb-csv-typed-apply');
  assert.equal(p.mock.last('pick-destination').body.program, 'blastp');
  await p.click('lb-run'); await p.finish();
  assert.equal(p.mock.last('search').body.csv_destination, '/Volumes/Lab/results.csv');
  assert.match(p.text('lb-status-text'), /CSV complete/);
  assert.equal(p.text('lb-csv-messages-text'), 'BLAST+ messages\nA title advisory\nSecond line');
  assert.equal(p.$('lb-tab-results').disabled, true);
  await p.click('lb-tab-library');
  assert.equal(p.shown('lb-csv-messages'), false);
  await p.click('lb-tab-search');
  assert.equal(p.shown('lb-csv-messages'), true);
  await p.click('lb-csv-messages-close'); await p.advance(1600);
  assert.equal(p.shown('lb-csv-messages'), false);
  await p.click('lb-run'); await p.finish();
  assert.equal(p.shown('lb-csv-messages'), true);
});

test('Library recovery messages clear on Refresh while search stays available', async () => {
  let diagnostics = ['Check permissions and refresh Library.', 'Another workspace needs attention.'];
  const p = await loadPage({afterResponse(url, body) {
    if (url.pathname.endsWith('/status')) body.library.recovery_diagnostics = diagnostics;
  }});
  await p.openLocal(); await inputs(p);
  assert.equal(p.$('lb-run').disabled, false);
  await p.click('lb-tab-library');
  assert.equal(p.text('lb-library-recovery'), diagnostics.join('\n'));
  diagnostics = [];
  await p.click('lb-library-refresh'); await p.finish();
  assert.equal(p.shown('lb-library-recovery'), false);
});

test('a limited preview explains partial and empty name lists until the input changes', async () => {
  const message = 'Name preview stopped at 8 MiB. Import reads the complete input.';
  let names = ['one\x01alias'];
  const p = await loadPage({afterResponse(url, body) {
    if (url.pathname.endsWith('/status') && body.outcome?.preview) {
      body.outcome.message = message; body.outcome.preview.names = names;
    }
  }});
  await p.openLocal(); await inputs(p);
  await p.click('lb-query-preview'); await p.finish();
  assert.equal(p.text('lb-query-preview-message'), message);
  assert.equal(p.text('lb-query-preview-names'), 'one␁alias');
  names = [];
  await p.click('lb-query-preview'); await p.finish();
  assert.equal(p.text('lb-query-preview-message'), message);
  assert.equal(p.shown('lb-query-preview-names'), false);
  await p.type('lb-query-paste', '>new\nMW');
  assert.equal(p.shown('lb-query-preview-message'), false);
});

test('file drops never navigate away and the desktop chooser updates only its input', async () => {
  const p = await loadPage();
  await p.openLocal();
  assert.equal(p.window.kblastLocal.filesDropped, undefined);
  for (const target of ['workspace-tab-local', 'lb-subject-choose']) {
    const event = types => new p.window.Event('drop', {dataTransfer: {types}});
    assert.equal(p.$(target).dispatchEvent(event(['Files'])), false);
    assert.equal(p.$(target).dispatchEvent(event(['text/plain'])), true);
  }
  await p.click('lb-subject-choose');
  assert.ok(p.$('lb-subject-files').children.length);
  assert.equal(p.$('lb-query-files').children.length, 0);
});

test('typed file paths and native dialog cancellation leave earlier files intact', async () => {
  const p = await loadPage({desktop: false});
  await p.openLocal();
  await p.type('lb-query-paths', '/Volumes/Lab/one.fa\n/Volumes/Lab/two.gbk'); await p.click('lb-query-paths-add');
  assert.equal(p.$('lb-query-files').children.length, 2);
  await p.type('lb-query-paths', '/Volumes/Lab/missing.fa'); await p.click('lb-query-paths-add');
  assert.equal(p.$('lb-query-files').children.length, 2);
  assert.match(p.text('lb-query-input-error'), /missing.fa/);
  p.mock.state.desktop = true; p.mock.state.pickCancelled = true;
  p.window.kblastLocal.requestClose(); await p.settle(); await p.click('lb-query-choose');
  assert.equal(p.$('lb-query-files').children.length, 2);
});

test('a delayed name preview cannot label a newer paste', async () => {
  const p = await loadPage();
  await p.openLocal(); await inputs(p); await p.click('lb-query-preview');
  await p.type('lb-query-paste', '>replacement\nMAT'); await p.finish();
  assert.equal(p.$('lb-query-preview-names').hidden, true);
});

test('editing a CSV destination invalidates an accepted path and ignores an earlier picker reply', async () => {
  let release;
  const p = await loadPage({desktop: false, afterResponse: async url => {
    if (url.pathname.endsWith('/pick-destination')) await new Promise(resolve => { release = resolve; });
  }});
  await p.openLocal(); await inputs(p); await p.click('lb-mode-csv');
  await p.type('lb-csv-typed-path', '/Volumes/Lab/first.csv'); await p.click('lb-csv-typed-apply');
  await p.type('lb-csv-typed-path', '/Volumes/Lab/second.csv');
  release(); await p.settle(); assert.equal(p.$('lb-run').disabled, true);
  await p.click('lb-csv-typed-apply'); release(); await p.settle();
  assert.equal(p.$('lb-run').disabled, false);
  await p.type('lb-csv-typed-path', '/Volumes/Lab/third.csv');
  assert.equal(p.$('lb-run').disabled, true);
  assert.ok(!p.text('lb-csv-destination-path').includes('second.csv'));
  assert.equal(p.shown('lb-csv-warning'), false);
});

test('an export path edited during validation needs its own submission', async () => {
  let release;
  const p = await resultPage({desktop: false, afterResponse: async url => {
    if (url.pathname.endsWith('/pick-destination')) await new Promise(resolve => { release = resolve; });
  }});
  await p.click('lb-export');
  await p.type('lb-export-typed-path', '/Volumes/Lab/first.csv'); await p.click('lb-export-go');
  await p.type('lb-export-typed-path', '/Volumes/Lab/second.csv');
  release(); await p.settle();
  assert.equal(p.mock.calls('result/export').length, 0);
  await p.click('lb-export-go'); release(); await p.settle();
  assert.equal(p.mock.last('result/export').body.destination, '/Volumes/Lab/second.csv');
});

test('rapid pager clicks advance from the page on screen for queries and Library sequences', async () => {
  const p = await resultPage({queryCount: 202});
  const doubleClick = async id => { p.$(id).click(); p.$(id).click(); await p.settle(); };
  await doubleClick('lb-queries-next');
  assert.equal(p.text('lb-queries-range'), '201–202 of 202 queries');
  await p.click('lb-tab-library'); await p.click(find(p, '[data-item="' + database.id + '"]'));
  await doubleClick('lb-seq-next');
  assert.equal(p.$('lb-sequences').firstElementChild.dataset.sequence, 'kb101');
});

test('changing pages of a long alignment identifies the copied columns and gives keyboard access', async () => {
  const p = await resultPage();
  await p.key(find(p, 'tr[data-hit="15"]'), 'Enter');
  assert.equal(p.document.activeElement.id, 'lb-alignment-title');
  await p.click('lb-hsp-next'); await p.click('lb-columns-next');
  assert.equal(p.text('lb-copy-alignment'), 'Copy visible segment');
  await p.click('lb-copy-alignment');
  assert.ok(p.clipboard.at(-1).includes(p.text('lb-alignment-columns')));
  await p.click('lb-run-details');
  assert.ok(!/\d+\.\d{5,} s/.test(p.text('lb-details-facts')));
});

test('removing the last browser file returns focus to the path editor', async () => {
  const p = await loadPage({desktop: false});
  await p.openLocal(); await p.type('lb-query-paths', '/Volumes/Lab/one.fa'); await p.click('lb-query-paths-add');
  await p.click(p.$('lb-query-files').querySelector('button'));
  assert.equal(p.document.activeElement.id, 'lb-query-paths');
});

test('query navigation and filtered Library sequence pages stay bounded', async () => {
  const p = await resultPage({queryCount: 202});
  assert.equal(p.$('lb-query-compact').children.length, 200);
  await p.click('lb-queries-next');
  assert.equal(p.$('lb-query-compact').value, 'kb201');
  assert.equal(p.$('lb-query-compact').children.length, 2);
  await p.click('lb-tab-library'); await p.click(find(p, '[data-item="' + database.id + '"]'));
  assert.equal(p.$('lb-sequences').children.length, 100);
  await p.click('lb-seq-next');
  assert.equal(p.$('lb-sequences').firstElementChild.dataset.sequence, 'kb101');
  await p.type('lb-seq-filter', 'record 46987');
  assert.equal(p.$('lb-sequences').children.length, 100);
  await p.advance(250);
  assert.equal(p.$('lb-sequences').children.length, 1);
  assert.equal(p.$('lb-sequences').firstElementChild.dataset.sequence, 'kb46987');
});

test('a failed clipboard write offers the complete FASTA for manual copy', async () => {
  const p = await loadPage();
  await p.openLocal(); await p.click('lb-tab-library'); await p.click(find(p, '[data-item="' + database.id + '"]'));
  await p.click(find(p, '[data-sequence=kb7]'));
  p.window.navigator.clipboard.writeText = async () => { throw new Error('Permission denied'); };
  await p.click('lb-sequence-copy');
  assert.equal(p.shown('lb-copy-dialog'), true);
  assert.equal(p.$('lb-copy-text').value.split('\n')[1].length, 12000);
  await p.escape('lb-copy-dialog');
  assert.equal(p.$('lb-copy-text').value, '');
});

test('close veto works from status alone in either workspace and Esc keeps both sessions', async () => {
  const p = await resultPage();
  await p.click('workspace-tab-ncbi');
  p.mock.requestClose('result', true);
  await p.advance(1500);
  assert.equal(p.shown('lb-close-dialog'), true);
  assert.equal(p.shown('lb-close-ncbi'), true);
  await p.escape('lb-close-dialog');
  assert.equal(p.mock.last('close').body.confirm, false);
  assert.ok(p.mock.state.result);
  p.mock.requestClose('result', true);
  p.window.kblastLocal.requestClose(); await p.settle();
  await p.click('lb-close-confirm');
  assert.equal(p.mock.state.closed, true);
  assert.equal(p.ncbiCalls().filter(r => r.method === 'POST').length, 0);
});

test('focus follows a finished search: Results on success, Run after a failure, even after a confirmation', async () => {
  const p = await resultPage();
  assert.equal(p.document.activeElement.id, 'lb-tab-results');
  await p.click('lb-tab-search');
  await p.click('lb-run'); await p.click('lb-confirm-go');
  await p.finish({fail: 'Check the query file.', details: 'Check the query file.'});
  assert.equal(p.document.activeElement.id, 'lb-run');
  assert.equal(p.shown('lb-alert-details'), false, 'details that repeat the message are not offered');
  assert.equal(p.$('lb-tab-results').disabled, false);
  await p.click('lb-run'); await p.click('lb-confirm-go'); await p.finish({fail: 'Check the query file.', details: 'blastp exited with status 3'});
  assert.equal(p.shown('lb-alert-details'), true);
});

test('a completed save is not requested again, so a rerun needs no Replace', async () => {
  const p = await loadPage();
  await p.openLocal(); await inputs(p);
  await p.click('lb-query-save'); await p.type('lb-query-save-name', 'Ten proteins');
  await p.click('lb-run'); await p.finish();
  assert.match(p.text('lb-status-saved'), /Saved Ten proteins in Saved Queries/);
  await p.click('lb-tab-search');
  assert.equal(p.$('lb-query-save').checked, false);
  assert.equal(p.$('lb-query-save-name').value, 'Ten proteins');
  await p.click('lb-run');
  assert.equal(p.text('lb-confirm-title'), 'Replace result?', 'only the held result asks for consent');
  await p.click('lb-confirm-go');
  assert.equal(p.mock.last('search').body.query.save, null);
});

test('Use in Search switches to a program that takes the item and keeps the other side', async () => {
  const p = await loadPage();
  await p.openLocal();
  await p.click('lb-program-tblastn');
  await p.click('lb-tab-library'); await p.click(find(p, '[data-item="' + database.id + '"]'));
  assert.equal(p.$('lb-item-use').disabled, false);
  assert.match(p.text('lb-item-use-note'), /from tblastn to blastp/);
  await p.click('lb-item-use');
  assert.equal(p.$('lb-program-blastp').checked, true);
  assert.equal(p.$('lb-subject-saved').value, database.id);
  assert.match(p.text('toast'), /Program: blastp/);
});

test('settings without BLAST+ lead with the folder choice instead of eight repeated problems', async () => {
  const p = await loadPage({desktop: false, toolchain: 'missing'});
  await p.openLocal();
  assert.equal(p.text('lb-setup-text'), '');
  assert.match(p.text('lb-setup-help'), /brew install blast/);
  await p.click('lb-settings-button');
  assert.equal(p.shown('lb-tool-scroll'), false);
  assert.equal(p.shown('lb-tools-message'), false);
  assert.match(p.text('lb-tools-source'), /looked in PATH/);
  assert.equal(p.document.querySelectorAll('#lb-tools .row-error').length, 0);
  await p.type('lb-tools-typed-path', '/Volumes/Lab/tools/bin'); await p.click('lb-tools-typed-apply'); await p.finish();
  assert.equal(p.shown('lb-tool-scroll'), true);
  assert.ok(Array.from(p.$('lb-tools').children).every(row => !/^\w+: /.test(row.children[2].textContent)), 'versions without the tool name');
});
