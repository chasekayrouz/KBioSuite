const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const M = require('../../../src/kblast/static/local-model.js');
const examples = JSON.parse(fs.readFileSync(path.join(__dirname, '../../kblast/local/wire_examples.json'), 'utf8'));
const defs = examples.definitions;
const prefs = examples.responses.preferences.body;
const supported = examples.status.ready.toolchain.supported;
const items = examples.responses.library.body.items;
const DATABASE = items.find(item => item.role === 'database').id, QUERY = items.find(item => item.role === 'query').id;
const keys = value => Object.keys(value).sort();
const file = (name) => ({path: '/Volumes/Lab/inputs/' + name, name, bytes: 4096});
function draft(program, change = {}) {
  let d = M.newDraft(defs, prefs);
  if (program !== d.program) d = M.changeProgram(d, program, defs, prefs, items).draft;
  return {...d, ...change};
}

test('a new draft starts from the contract defaults', () => {
  const d = M.newDraft(defs, {...prefs, threads: 4});
  assert.equal(d.program, 'blastp');
  assert.equal(d.mode, 'alignments');
  assert.deepEqual({evalue: d.settings.evalue, targets: d.settings.max_targets, threads: d.settings.threads}, {evalue: '10', targets: 500, threads: 4});
  assert.deepEqual(d.csv, {semantics: 'hits', fields: defs.export_defaults.hits});
  assert.deepEqual(d.query.template, prefs.protein_template);
  assert.notEqual(d.query.template.fields, prefs.protein_template.fields, 'the draft must not alias stored preferences');
});

test('search requests for all five programs carry only the settings their installed program supports', () => {
  const expected = {
    blastn: ['evalue', 'max_targets', 'threads', 'word_size', 'reward', 'penalty', 'identity', 'gap_open', 'gap_extend', 'filtering', 'soft_masking', 'coverage', 'strand'],
    blastp: ['evalue', 'max_targets', 'threads', 'word_size', 'matrix', 'gap_open', 'gap_extend', 'filtering', 'soft_masking', 'coverage'],
    blastx: ['evalue', 'max_targets', 'threads', 'word_size', 'matrix', 'gap_open', 'gap_extend', 'filtering', 'soft_masking', 'coverage', 'strand'],
    tblastn: ['evalue', 'max_targets', 'threads', 'word_size', 'matrix', 'gap_open', 'gap_extend', 'filtering', 'soft_masking', 'coverage'],
    tblastx: ['evalue', 'max_targets', 'threads', 'word_size', 'matrix', 'filtering', 'soft_masking', 'coverage', 'strand'],
  };
  for (const program of defs.programs) {
    const d = draft(program.id);
    d.query = {...d.query, kind: 'paste', paste: '>q\nMKV'};
    d.subject = {...d.subject, kind: 'files', files: [file('subjects.fa')]};
    const body = M.searchRequest(d, defs, supported);
    assert.equal(body.program, program.id);
    assert.deepEqual(keys(body.settings), [...expected[program.id]].sort(), program.id);
    assert.deepEqual(keys(body), ['discard_current', 'mode', 'program', 'query', 'settings', 'subject']);
    assert.equal(typeof body.settings.max_targets, 'number');
    assert.equal(typeof body.settings.evalue, 'string');
    assert.deepEqual(body.query.template, prefs[program.query + '_template']);
    assert.deepEqual(body.subject.template, prefs[program.subject + '_template']);
    assert.equal(body.discard_current, false);
  }
});

test('each input kind produces the contract shape, and a saved side sends nothing but its id', () => {
  const d = draft('blastp');
  d.query = {...d.query, kind: 'files', files: [file('a.fa'), file('b.gbk')], save: true, name: '  My queries  '};
  d.subject = {...d.subject, kind: 'saved', savedId: DATABASE, save: true, name: 'ignored'};
  const body = M.searchRequest(d, defs, supported);
  assert.deepEqual(body.query, {input: {kind: 'files', paths: ['/Volumes/Lab/inputs/a.fa', '/Volumes/Lab/inputs/b.gbk']}, template: prefs.protein_template, save: {name: 'My queries', replacing: null}});
  assert.deepEqual(body.subject, {input: {kind: 'saved', id: DATABASE}});
  d.query = {...d.query, kind: 'paste', paste: ' >q\nMKV\n', save: false};
  assert.deepEqual(M.searchRequest(d, defs, supported).query, {input: {kind: 'paste', text: ' >q\nMKV\n'}, template: prefs.protein_template, save: null});
  // The shared example bodies and the page's bodies have the same members.
  assert.deepEqual(keys(M.searchRequest(d, defs, supported).query), keys(examples.requests.search.query));
  assert.deepEqual(keys(body.subject), keys(examples.requests.search.subject));
});

test('explicit consents are the only way replacing and discard_current are set', () => {
  const d = draft('blastp');
  d.query = {...d.query, kind: 'paste', paste: 'MKV', save: true, name: 'Q'};
  d.subject = {...d.subject, kind: 'paste', paste: 'MKV', save: true, name: 'D'};
  const plain = M.searchRequest(d, defs, supported);
  assert.equal(plain.query.save.replacing, null);
  assert.equal(plain.subject.save.replacing, null);
  const consented = M.searchRequest(d, defs, supported, {replacing: {subject: DATABASE}, discard: true});
  assert.equal(consented.query.save.replacing, null);
  assert.equal(consented.subject.save.replacing, DATABASE);
  assert.equal(consented.discard_current, true);
});

test('CSV-only adds row options and destination, other modes never do', () => {
  const d = draft('blastx', {mode: 'csv', csv: M.withSemantics(defs, 'hsps'), csvDestination: {path: '/Volumes/Lab/exports/out.csv', name: 'out.csv', exists: false}});
  d.query = {...d.query, kind: 'paste', paste: 'ACGT'}; d.subject = {...d.subject, kind: 'saved', savedId: DATABASE};
  const body = M.searchRequest(d, defs, supported);
  assert.deepEqual(body.csv, {semantics: 'hsps', fields: defs.export_defaults.hsps});
  assert.deepEqual(body.csv, examples.requests.search_csv.csv);
  assert.equal(body.csv_destination, '/Volumes/Lab/exports/out.csv');
  assert.deepEqual(keys(body), keys(examples.requests.search_csv));
  assert.ok(!('csv' in M.searchRequest({...d, mode: 'table'}, defs, supported)));
});

test('settings are trimmed, typed and withheld when the program cannot take them', () => {
  const d = draft('blastn');
  d.settings = {...d.settings, evalue: ' 1e-5 ', max_targets: '250', threads: '4', word_size: ' 11 ', identity: '90', matrix: 'BLOSUM62'};
  const s = M.settingsPayload(d, defs, supported);
  assert.deepEqual([s.evalue, s.max_targets, s.threads, s.word_size, s.identity], ['1e-5', 250, 4, '11', '90']);
  assert.ok(!('matrix' in s), 'blastn has no matrix');
  // Before a probe nothing advanced is known to be supported, and the thread count is still sent.
  const unprobed = M.settingsPayload(d, defs, examples.status.unchecked.toolchain.supported);
  assert.deepEqual(keys(unprobed), ['evalue', 'max_targets', 'threads']);
  // A program without -num_threads gets the only count it accepts.
  const none = {...supported, blastn: supported.blastn.filter(flag => flag !== 'num_threads')};
  assert.equal(M.settingsPayload(d, defs, none).threads, 1);
  assert.equal(M.threadsVisible(defs, 'blastn', none), false);
});

test('advanced controls follow the rule table and the probed flags', () => {
  const names = program => M.settingControls(defs, program, supported).map(control => control.name);
  assert.deepEqual(names('blastn'), ['word_size', 'reward', 'penalty', 'identity', 'gap_open', 'gap_extend', 'filtering', 'soft_masking', 'coverage', 'strand']);
  assert.deepEqual(names('blastp'), ['word_size', 'matrix', 'gap_open', 'gap_extend', 'filtering', 'soft_masking', 'coverage']);
  assert.deepEqual(names('tblastx'), ['word_size', 'matrix', 'filtering', 'soft_masking', 'coverage', 'strand']);
  assert.deepEqual(names('tblastn').includes('strand'), false, 'a protein query has no strand');
  assert.deepEqual(M.settingControls(defs, 'blastp', examples.status.unchecked.toolchain.supported), []);
  assert.deepEqual(M.settingControls(defs, 'blastp', {...supported, blastp: ['matrix']}).map(control => control.name), ['matrix']);
  const filter = program => M.settingControls(defs, program, supported).find(control => control.name === 'filtering').label;
  assert.match(filter('blastn'), /DUST/); assert.match(filter('blastp'), /SEG/);
  const matrix = M.settingControls(defs, 'blastp', supported).find(control => control.name === 'matrix');
  assert.deepEqual(matrix.choices[0], {value: '', label: 'Default'});
  assert.equal(matrix.choices.length, defs.settings.matrices.length + 1);
  assert.deepEqual(M.settingControls(defs, 'blastx', supported).find(control => control.name === 'strand').choices.map(choice => choice.label), ['Both', 'Plus', 'Minus']);
});

test('changing program keeps the basic settings, resets the rest and clears saved items it cannot use', () => {
  let d = draft('blastp');
  d.settings = {...d.settings, evalue: '1e-5', max_targets: 50, threads: 6, matrix: 'PAM30', coverage: '80'};
  d.query = {...d.query, kind: 'saved', savedId: QUERY, templateEdited: true, template: {fields: ['gene'], delimiter: '_'}};
  d.subject = {...d.subject, kind: 'saved', savedId: DATABASE};
  const toBlastx = M.changeProgram(d, 'blastx', defs, prefs, items);
  assert.deepEqual([toBlastx.draft.settings.evalue, toBlastx.draft.settings.max_targets, toBlastx.draft.settings.threads], ['1e-5', 50, 6]);
  assert.deepEqual([toBlastx.draft.settings.matrix, toBlastx.draft.settings.coverage], ['', '']);
  assert.deepEqual(toBlastx.resetSettings.sort(), ['coverage', 'matrix']);
  assert.equal(toBlastx.draft.query.savedId, null, 'a protein query cannot feed blastx');
  assert.equal(toBlastx.draft.subject.savedId, DATABASE, 'a protein database still fits blastx');
  assert.deepEqual(toBlastx.cleared.map(entry => entry.side), ['query']);
  assert.deepEqual(toBlastx.draft.query.template, prefs.nucleotide_template, 'a side whose molecule changed takes the stored default');
  assert.match(toBlastx.announcement, /Settings for blastx: advanced options reset/);
  assert.match(toBlastx.announcement, /Unknown cluster proteins cannot be used with blastx/);
  // Same molecules on both sides: nothing is cleared and an edited template survives.
  const toTblastn = M.changeProgram(d, 'tblastn', defs, prefs, items);
  assert.equal(toTblastn.draft.query.savedId, QUERY);
  assert.deepEqual(toTblastn.draft.query.template, {fields: ['gene'], delimiter: '_'});
  assert.equal(toTblastn.draft.subject.savedId, null);
  assert.equal(d.query.savedId, QUERY, 'the previous draft is not mutated');
});

test('saved items are offered by role and molecule, with a count of what is hidden', () => {
  assert.deepEqual(M.compatibleItems(items, 'database', 'protein').map(item => item.id), [DATABASE]);
  assert.deepEqual(M.compatibleItems(items, 'database', 'nucleotide'), []);
  assert.equal(M.hiddenItemsNote(items, 'database', 'nucleotide', 'blastn'), '1 protein database hidden: not usable with blastn.');
  assert.equal(M.hiddenItemsNote(items, 'database', 'protein', 'blastp'), '');
  // Use in Search keeps a program that fits; otherwise it picks the one that keeps the other
  // side's molecule and says so.
  assert.equal(M.programForItem(defs, items[0], 'blastp'), 'blastp');
  assert.equal(M.useInSearchNote(defs, items[0], 'blastp'), '');
  assert.equal(M.programForItem(defs, items[0], 'tblastn'), 'blastp');
  assert.equal(M.programForItem(defs, items[0], 'tblastx'), 'blastx');
  assert.equal(M.useInSearchNote(defs, items[0], 'tblastn'), 'Use in Search switches the program from tblastn to blastp (protein query → protein database).');
  const nucleotideDatabase = {...items[0], molecule: 'nucleotide'}, nucleotideQuery = {...items[0], role: 'query', molecule: 'nucleotide'};
  assert.equal(M.programForItem(defs, nucleotideDatabase, 'blastp'), 'tblastn');
  assert.equal(M.programForItem(defs, nucleotideDatabase, 'blastx'), 'blastn');
  assert.equal(M.programForItem(defs, nucleotideQuery, 'blastp'), 'blastx');
  assert.equal(M.programForItem(defs, nucleotideQuery, 'tblastn'), 'blastn');
  assert.equal(M.itemLine(defs, items[0]), '46,987 sequences · 28,214,530 aa');
});

test('a search is checked before it is sent', () => {
  const d = draft('blastp');
  const messages = () => M.searchProblems(d, defs, supported).map(problem => problem.field);
  assert.deepEqual(messages(), ['query', 'subject']);
  d.query = {...d.query, kind: 'paste', paste: 'MKV', save: true, name: '  '};
  d.subject = {...d.subject, kind: 'saved', savedId: DATABASE};
  assert.deepEqual(messages(), ['query-name']);
  d.query.name = 'Q';
  d.settings = {...d.settings, evalue: '-1', max_targets: '0', threads: '1.5', coverage: '101', word_size: 'three'};
  assert.deepEqual(messages(), ['evalue', 'max_targets', 'threads', 'word_size', 'coverage']);
  d.settings = {...defs.settings.defaults};
  d.mode = 'csv';
  assert.deepEqual(messages(), ['csv-destination']);
  d.csv = {semantics: 'hits', fields: []};
  assert.deepEqual(messages(), ['csv-fields', 'csv-destination']);
});

test('numbers follow the server grammar, not Number()', () => {
  for (const good of ['10', '1e-5', '5.', '.5', '+3', '-2', '0x10', '0x1p-2', '1E5']) assert.notEqual(M.finiteNumber(good), null, good);
  for (const bad of ['', ' 1', '1 ', '1_000', 'Infinity', 'NaN', '1e999', '0X10', '1,5', 'abc', '--1', null, 5]) assert.equal(M.finiteNumber(bad), null, String(bad));
  assert.equal(M.finiteNumber('0x10'), 16);
  assert.equal(M.finiteNumber('0x1p-2'), 0.25);
  assert.equal(M.finiteNumber('0x.8'), 0.5);
});

test('Library creation and name preview requests', () => {
  const create = {role: 'database', molecule: null, name: ' ', input: M.newSide(defs, prefs, 'protein')};
  assert.deepEqual(M.createProblems(create).map(problem => problem.field), ['molecule', 'name', 'input']);
  create.molecule = 'protein'; create.name = ' Example proteins '; create.input.files = [file('example_proteins.fasta')];
  create.input.template = {fields: ['product', 'locus_tag'], delimiter: ' / '};
  assert.deepEqual(M.createProblems(create), []);
  const body = M.createRequest(create, DATABASE);
  assert.deepEqual(body, {role: 'database', molecule: 'protein', input: {kind: 'files', paths: ['/Volumes/Lab/inputs/example_proteins.fasta']},
    template: {fields: ['product', 'locus_tag'], delimiter: ' / '}, save: {name: 'Example proteins', replacing: DATABASE}});
  assert.deepEqual(keys(body), keys(examples.requests.library_create));
  assert.equal(M.createRequest(create).save.replacing, null);
  assert.deepEqual(keys(M.previewRequest(create.input, 'protein')), keys(examples.requests.preview_names));
});

test('field order editing never duplicates, drops or leaves the list', () => {
  const fields = ['a', 'b', 'c'];
  assert.deepEqual(M.moveItem(fields, 2, -1), ['a', 'c', 'b']);
  assert.deepEqual(M.moveItem(fields, 0, 1), ['b', 'a', 'c']);
  assert.deepEqual(M.moveItem(fields, 0, -1), fields);
  assert.deepEqual(M.moveItem(fields, 2, 1), fields);
  assert.deepEqual(M.removeItem(fields, 1), ['a', 'c']);
  assert.deepEqual(M.addItem(fields, 'd'), ['a', 'b', 'c', 'd']);
  assert.deepEqual(M.addItem(fields, 'b'), fields);
  assert.deepEqual(fields, ['a', 'b', 'c'], 'the edited list is a copy');
  assert.deepEqual(M.remaining(defs.name_fields.protein, ['gene', 'product']), ['locus_tag', 'protein_id', 'record identifier', 'CDS coordinates']);
  const hits = M.availableExportFields(defs, 'hits', defs.export_defaults.hits).map(field => field.id);
  assert.ok(hits.includes('total_hsp_bit_score'));
  for (const level of ['hits', 'hsps']) {
    assert.deepEqual(defs.export_defaults[level].slice(0, 4), ['query_name', 'query_id', 'subject_name', 'subject_id']);
    const unselected = M.availableExportFields(defs, level, defs.export_defaults[level]);
    assert.ok(unselected.every(field => !defs.export_defaults[level].includes(field.id)));
  }
  assert.ok(!hits.includes('hsp_bit_score') && !hits.includes('query_name'), 'no fields of the other row level, none already chosen');
  assert.deepEqual(M.withSemantics(defs, 'hsps'), {semantics: 'hsps', fields: defs.export_defaults.hsps});
  assert.notEqual(M.withSemantics(defs, 'hsps').fields, defs.export_defaults.hsps);
  assert.equal(M.exportFieldLabel(defs, 'max_hsp_bit_score'), 'Max HSP bit score');
});

test('export scope: whole-run formats ignore everything, others use the applied filter and the selection', () => {
  const format = id => defs.export_formats.find(f => f.id === id);
  const view = {queryId: 'kb1', appliedFilter: 'synthase', selected: new Set([12, 3])};
  const choice = {allQueries: false, selectedOnly: true, useFilter: true};
  assert.deepEqual(M.exportScope(format('csv'), choice, view), {...examples.requests.export_csv.scope, selected: [3, 12]});
  assert.deepEqual(M.exportScope(format('fasta'), {allQueries: true, selectedOnly: false, useFilter: false}, view), {query_id: null, filter: '', selected: null});
  for (const whole of ['xml', 'text']) assert.deepEqual(M.exportScope(format(whole), choice, view), examples.requests.export_xml.scope);
  const options = {semantics: 'hits', fields: defs.export_defaults.hits};
  const csv = M.exportRequest('R', format('csv'), choice, view, options, '/Volumes/Lab/exports/hits.csv');
  assert.deepEqual(keys(csv), keys(examples.requests.export_csv));
  assert.deepEqual(csv.options, examples.requests.export_csv.options);
  const xml = M.exportRequest('R', format('xml'), choice, view, options, '/Volumes/Lab/exports/report.xml');
  assert.deepEqual(keys(xml), keys(examples.requests.export_xml));
  assert.ok(!('options' in M.exportRequest('R', format('html'), choice, view, options, '/x.html')));
  assert.match(M.exportProblem(format('csv'), choice, {...view, selected: new Set()}, options), /Select at least one hit/);
  assert.equal(M.exportProblem(format('xml'), choice, {...view, selected: new Set()}, options), '');
  assert.match(M.exportProblem(format('tsv'), {...choice, selectedOnly: false}, view, {semantics: 'hits', fields: []}), /at least one field/);
  assert.match(M.exportProblem(format('csv'), {...choice, selectedOnly: false}, {...view, queryId: null}, options), /Choose a query/);
  assert.deepEqual(M.exportFormats(defs, {has_overview: false}).map(f => f.id), ['csv', 'tsv', 'html', 'xml', 'text', 'fasta']);
  assert.ok(M.exportFormats(defs, {has_overview: true}).some(f => f.id === 'svg'));
  assert.match(M.exportNote(format('xml'), {}, defs), /every query\. Filters and selections do not apply/);
  assert.match(M.exportNote(format('fasta'), {subject: {molecule: 'nucleotide'}}, defs), /Full-length nucleotide subjects, once per local ID/);
});

test('selection is a set of hit ids that survives pages, sorts and filters', () => {
  const page1 = [{id: 1}, {id: 2}], page2 = [{id: 3}];
  let selected = M.toggleSelection(new Set(), 2);
  selected = M.toggleSelection(selected, 3, true);
  assert.deepEqual([...selected].sort(), [2, 3]);
  assert.equal(M.pageSelection(page1, selected), 'some');
  assert.equal(M.pageSelection(page2, selected), 'all');
  assert.equal(M.pageSelection([], selected), 'none');
  selected = M.setPageSelection(page1, selected, true);
  assert.deepEqual([...selected].sort(), [1, 2, 3]);
  selected = M.setPageSelection(page1, selected, false);
  assert.deepEqual([...selected], [3], 'clearing a page keeps selections on other pages');
  assert.equal(M.toggleSelection(selected, 3).size, 0);
  assert.equal(M.sortState(defs, 'score', 'score'), 'descending');
  assert.equal(M.sortState(defs, 'evalue', 'evalue'), 'ascending');
  assert.equal(M.sortState(defs, 'score', 'name'), 'none');
});

test('alignment blocks: 60 columns, identities marked, coordinates advance only over residues', () => {
  const page = {hsp: {query_sequence: 'MKV-LAAGT', subject_sequence: 'MKVALAA-T'}, query_cursor: 1, subject_cursor: 5, query_step: 1, subject_step: 1};
  assert.deepEqual(M.alignmentBlocks(page, 4), [
    {query: 'MKV-', subject: 'MKVA', match: '||| ', queryStart: 1, subjectStart: 5, queryEnd: 3, subjectEnd: 8},
    {query: 'LAAG', subject: 'LAA-', match: '||| ', queryStart: 4, subjectStart: 9, queryEnd: 7, subjectEnd: 11},
    {query: 'T', subject: 'T', match: '|', queryStart: 8, subjectStart: 12, queryEnd: 8, subjectEnd: 12},
  ]);
  assert.equal(M.alignmentText(page, 4), [
    'Query           1  MKV-  3', '                   ||| ', 'Subject         5  MKVA  8', '',
    'Query           4  LAAG  7', '                   ||| ', 'Subject         9  LAA-  11', '',
    'Query           8  T  8', '                   |', 'Subject        12  T  12', '',
  ].join('\n'));
  const wide = {...page, hsp: {query_sequence: 'MK'.repeat(40), subject_sequence: 'MK'.repeat(40)}};
  assert.deepEqual(M.alignmentBlocks(wide).map(block => [block.query.length, block.queryStart, block.queryEnd]), [[60, 1, 60], [20, 61, 80]]);
  // A block of gaps on one side does not move that side's coordinate.
  const gaps = M.alignmentBlocks({hsp: {query_sequence: '----MK', subject_sequence: 'ACDEMK'}, query_cursor: 7, subject_cursor: 1, query_step: 1, subject_step: 1}, 4);
  assert.deepEqual([gaps[0].queryStart, gaps[0].queryEnd, gaps[1].queryStart, gaps[1].queryEnd], [7, 7, 7, 8]);
  assert.equal(gaps[0].match, '    ', 'a gap never counts as an identity');
});

test('alignment coordinates: reverse strands count down and translated sides step by three', () => {
  // tblastn on the reverse strand: protein query, subject nucleotides read downwards in codons.
  const reverse = M.alignmentBlocks({hsp: {query_sequence: 'MKVL', subject_sequence: 'MK-L'}, query_cursor: 10, subject_cursor: 900, query_step: 1, subject_step: -3}, 2);
  assert.deepEqual(reverse.map(block => [block.queryStart, block.queryEnd, block.subjectStart, block.subjectEnd]), [[10, 11, 900, 895], [12, 13, 894, 892]]);
  // blastx forward: each query residue covers three bases.
  const translated = M.alignmentBlocks({hsp: {query_sequence: 'MKVL', subject_sequence: 'MKVL'}, query_cursor: 100, subject_cursor: 1, query_step: 3, subject_step: 1}, 2);
  assert.deepEqual(translated.map(block => [block.queryStart, block.queryEnd]), [[100, 105], [106, 111]]);
  // tblastx with both sides reversed.
  const both = M.alignmentBlocks({hsp: {query_sequence: 'MK', subject_sequence: 'M-'}, query_cursor: 30, subject_cursor: 60, query_step: -3, subject_step: -3});
  assert.deepEqual([both[0].queryStart, both[0].queryEnd, both[0].subjectStart, both[0].subjectEnd], [30, 25, 60, 58]);
  // blastn minus strand: one base per column, counting down.
  const minus = M.alignmentBlocks({hsp: {query_sequence: 'ACGT', subject_sequence: 'ACGT'}, query_cursor: 1, subject_cursor: 40, query_step: 1, subject_step: -1});
  assert.deepEqual([minus[0].subjectStart, minus[0].subjectEnd], [40, 37]);
});

test('a later alignment segment continues where the previous one stopped', () => {
  const example = examples.responses.result_alignment.body;
  const text = M.alignmentText(example);
  assert.equal(text, ['Query           1  MTELDRAF-AVPAPGT  15', '                   |||||||| |||| ||', 'Subject         5  MTELDRAFEAVPA-GT  19', ''].join('\n'));
  const size = defs.limits.alignment_columns;
  assert.deepEqual(M.columnRange(example, size), {from: 1, to: 16, total: 16, hasPrevious: false, hasNext: false, previous: 0, next: 600, text: 'Columns 1–16 of 16'});
  const second = {...example, offset: 600, total_columns: 1804, hsp: {...example.hsp, query_sequence: 'MK'.repeat(300), subject_sequence: 'MK'.repeat(300)}};
  const range = M.columnRange(second, size);
  assert.deepEqual([range.from, range.to, range.hasPrevious, range.hasNext, range.previous, range.next], [601, 1200, true, true, 0, 1200]);
  assert.equal(range.text, 'Columns 601–1,200 of 1,804');
  assert.match(M.alignmentStats(example), /^HSP 1\/1 · 812 bits · E = 1\.00e-180 · identity 96\.2% · length 411 · gaps 0 · Query 1→411 frame 0 · Subject 5→415 frame 0 · 1-based inclusive$/);
  // With its program, a span names a frame only where the program translates and a strand only
  // for untranslated nucleotides.
  const program = id => M.programOf(defs, id), framed = (q, s) => ({...example, hsp: {...example.hsp, query_frame: q, subject_frame: s}});
  assert.match(M.alignmentStats(example, program('blastp')), / · Query 1→411 · Subject 5→415 · 1-based inclusive$/);
  assert.match(M.alignmentStats(framed(1, -1), program('blastn')), / · Query 1→411 plus strand · Subject 5→415 minus strand · /);
  assert.match(M.alignmentStats(framed(-3, 0), program('blastx')), / · Query 1→411 frame -3 · Subject 5→415 · /);
  assert.match(M.alignmentStats(framed(0, 2), program('tblastn')), / · Query 1→411 · Subject 5→415 frame \+2 · /);
  assert.match(M.alignmentStats(framed(1, -2), program('tblastx')), / · Query 1→411 frame \+1 · Subject 5→415 frame -2 · /);
});

test('overview: one bar per hit from its best HSP, banded by bit score, never by color alone', () => {
  const bands = defs.score_band_bits;
  assert.deepEqual([39.9, 40, 49.9, 50, 79.9, 80, 199.9, 200, 5000].map(bits => M.scoreBand(bits, bands)), [0, 1, 1, 2, 2, 3, 3, 4, 4]);
  // Half-open bands, worded like the exported SVG legend: 49.5 bits is in "40–<50".
  assert.deepEqual(M.scoreLegend(bands).map(entry => entry.label), ['<40 bits', '40–<50 bits', '50–<80 bits', '80–<200 bits', '≥200 bits']);
  assert.equal(M.scoreLegend(bands)[M.scoreBand(49.5, bands)].label, '40–<50 bits');
  const hits = examples.responses.result_hits.body.rows, query = examples.responses.result_hits.body.query;
  const layout = M.overviewLayout(query, hits, bands);
  assert.equal(layout.width, 900);
  assert.equal(layout.height, 35 + 2 * 15);
  assert.deepEqual(layout.ticks.map(tick => tick.label), ['1', '103', '206', '309', '412']);
  assert.deepEqual([layout.ticks[0].anchor, layout.ticks[4].anchor], ['start', 'end']);
  const plot = layout.axis.x2 - layout.axis.x1, [first, second] = layout.rows;
  assert.equal(first.x, layout.axis.x1);                                   // query 1..411 of 412
  assert.ok(Math.abs(first.width - 411 / 412 * plot) < 1e-9);
  assert.ok(Math.abs(second.x - (layout.axis.x1 + 29 / 412 * plot)) < 1e-9);   // query 30..229
  assert.ok(Math.abs(second.width - 200 / 412 * plot) < 1e-9);
  assert.deepEqual([first.band, second.band], [4, 2]);
  assert.deepEqual([first.y, second.y], [30, 45]);
  assert.equal(first.bits, '812 bits');
  assert.match(second.title, /query 30→229 · 61\.2 bits \(50–<80 bits\)$/);
  assert.ok(second.title.startsWith(hits[1].subject_name), 'the full untrusted name is kept as text');
  assert.equal(second.label.length, 25);
  // A reversed query span is drawn from its lower end with the same width; a tiny one stays visible.
  const reversed = M.overviewLayout({length: 1000}, [{id: 1, subject_name: 's', best: {query_start: 900, query_end: 801, bit_score: 45}}, {id: 2, subject_name: 't', best: {query_start: 5, query_end: 5, bit_score: 10}}], bands, 900);
  assert.ok(Math.abs(reversed.rows[0].x - (190 + 800 / 1000 * plot)) < 1e-9);
  assert.ok(Math.abs(reversed.rows[0].width - 100 / 1000 * plot) < 1e-9);
  assert.equal(reversed.rows[1].width, 1);
  assert.deepEqual(reversed.rows.map(row => row.band), [1, 0]);
});

test('numbers, sizes and durations are formatted the way Kblast shows them', () => {
  assert.equal(M.count(46987), '46,987'); assert.equal(M.count(null), '—');
  assert.equal(M.fixed(98.54), '98.5'); assert.equal(M.fixed(812), '812');
  assert.equal(M.evalue(0), '0'); assert.equal(M.evalue(2.5e-9), '2.50e-9'); assert.equal(M.evalue(1e-180), '1.00e-180');
  assert.deepEqual([9.9e-4, 0.001, 0.0123, 0.456, 2.7, 9.96, 12.4].map(M.evalue), ['9.90e-4', '0.001', '0.012', '0.46', '2.7', '10.0', '12']);
  assert.deepEqual([95, 86.66, null].map(value => M.decimal(value)), ['95.0', '86.7', '—']);
  assert.equal(M.versionOnly('blastp: 2.17.0+'), '2.17.0+'); assert.equal(M.versionOnly('2.17.0+'), '2.17.0+'); assert.equal(M.versionOnly(null), null);
  assert.deepEqual([0, 1, 999, 1000, 126976, 103219200, 2.5e9].map(M.bytes), ['0 bytes', '1 byte', '999 bytes', '1.0 KB', '127 KB', '103 MB', '2.5 GB']);
  assert.equal(M.bytes(null), 'not measured');
  assert.deepEqual([0, 3.21, 59.9, 60, 125].map(M.elapsed), ['0 s', '3 s', '59 s', '1 m 00 s', '2 m 05 s']);
  assert.equal(M.seconds(4.197), '4.2 s'); assert.equal(M.seconds(41.3), '41 s');
  assert.equal(M.seconds(0.003287), '3 ms');
  assert.equal(M.commandLine(["blastp", "-query", "A B's/input.fa"]), "blastp -query 'A B'\\''s/input.fa'");
  assert.match(M.MODE_NOTES.table, /Pairwise text and XML/);
  assert.equal(M.plural(1, 'sequence'), '1 sequence'); assert.equal(M.plural(2, 'query', 'queries'), '2 queries');
  assert.equal(M.middle('/Volumes/Lab/exports/a-very-long-file-name.csv', 21), '/Volumes/L…e-name.csv');
  assert.equal(M.middle('short', 21), 'short');
  assert.equal(M.baseName('/Volumes/Lab/exports/hits.csv'), 'hits.csv');
  assert.equal(M.utf8Length('aé€😀'), 1 + 2 + 3 + 4);
  assert.deepEqual(M.pageRange(50, 50, 147), {from: 51, to: 100, total: 147, hasPrevious: true, hasNext: true, previous: 0, next: 100, text: '51–100 of 147'});
  assert.deepEqual([M.pageRange(100, 50, 147).hasNext, M.pageRange(0, 50, 0).text], [false, '0']);
});

test('the paste hint counts header lines and reports UTF-8 bytes against the request limit', () => {
  assert.equal(M.pasteSummary('', 1000).records, 0);
  assert.equal(M.pasteSummary('>a\nMKV\n>b\nMK\n', 1e6).text, '2 records · 13 bytes');
  assert.match(M.pasteSummary('MKVLAA', 1e6).text, /^1 record · 6 bytes · raw sequence, named unnamed$/);
  assert.equal(M.utf8Length('é🧪\ud800x'), Buffer.byteLength('é🧪\ud800x'));
  assert.equal(M.pasteSummary('MK'.repeat(40000), 100000).tooLarge, false);
  const big = M.pasteSummary('>a\n' + 'MK'.repeat(50000), 100000);
  assert.equal(big.tooLarge, true);
  assert.match(big.text, /Save this as a file and use Files/);
});

test('status snapshots drive the chip, the idle line and the polling cadence', () => {
  const S = examples.status;
  assert.equal(M.pollDelay(S.ready), 1500); assert.equal(M.pollDelay(S.searching), 250); assert.equal(M.pollDelay(null), 1500);
  assert.deepEqual(M.chip(S.ready), {text: 'BLAST+ 2.17.0+ · ready', tone: 'ready'});
  assert.deepEqual(M.chip(S.unchecked), {text: 'BLAST+ not checked yet', tone: 'pending'});
  assert.deepEqual(M.chip(S.checking), {text: 'Checking BLAST+…', tone: 'pending'});
  assert.deepEqual(M.chip(S.missing), {text: 'BLAST+ not found', tone: 'problem'});
  assert.deepEqual(M.chip(S.problem), {text: 'BLAST+ needs attention', tone: 'problem'});
  assert.deepEqual(M.chip(S.supervisor_missing), {text: 'Local BLAST unavailable', tone: 'problem'});
  const old = {...S.ready, toolchain: {...S.ready.toolchain, version: '2.16.0+', qualified: false}};
  assert.deepEqual(M.chip(old), {text: 'BLAST+ 2.16.0+ · ready, not qualified', tone: 'attention'});
  assert.equal(M.idleLine(S.ready), 'BLAST+ 2.17.0+ is ready.');
  assert.equal(M.idleLine({...S.ready, outcome: null}), 'BLAST+ 2.17.0+ · 8 of 8 tools ready');
  assert.match(M.idleLine({...old, outcome: null}), /not qualified for Kblast$/);
  assert.equal(M.idleLine(S.missing), S.missing.blocked);
  assert.equal(M.idleLine(S.cancelled), 'Search cancelled. Items already saved stay in the Library.');
  assert.deepEqual(M.toolsReady(S.problem.toolchain), {ready: 7, total: 8});
  assert.equal(M.savedLine(S.searching.operation.saved, defs), 'Saved Unknown cluster proteins in Saved Queries');
  assert.notEqual(M.outcomeKey(S.ready.outcome), M.outcomeKey(S.export_completed.outcome));
  assert.equal(M.outcomeKey(null), '');
  assert.equal(M.offlineNote(S.ready), 'Runs locally with BLAST+ 2.17.0+. Nothing leaves this Mac.');
  assert.equal(M.runLabel({program: 'tblastn'}, S.ready), 'Run tblastn');
  assert.equal(M.runLabel({program: 'blastp'}, S.searching), 'Search in progress');
  assert.equal(M.busyMessage(examples.responses.busy.body.busy), 'Another Local BLAST operation is running (Running blastp). Wait for it to finish or cancel it, then try again.');
  assert.equal(M.resultSummary(S.result.result), 'blastp · 10 queries · Example proteins (46,987 sequences) · 4.2 s to table');
  assert.equal(M.programCaption(defs, 'blastn', S.ready.toolchain.tasks), 'nucleotide query → nucleotide database · task megablast');
  assert.equal(M.programCaption(defs, 'blastn', null), 'nucleotide query → nucleotide database · task megablast');
  assert.equal(M.programCaption(defs, 'blastn', {blastn: 'blastn'}), 'nucleotide query → nucleotide database · task blastn (default of the installed BLAST+)');
});
