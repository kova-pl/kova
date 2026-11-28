import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { performance } from 'node:perf_hooks';
import { pathToFileURL } from 'node:url';
import clientModule from './src/lsp_client.js';

const executable = process.platform === 'win32' ? 'kovar.exe' : 'kovar';
const compiler = path.resolve(process.argv[2] ?? path.join('build', 'release', executable));
const { LspClient } = clientModule;

const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'kovar lsp – ')));
const mainPath = path.join(root, 'main – demo.kova');
const helperPath = path.join(root, 'helper.kova');
const lintedPath = path.join(root, 'linted.kova');
const cachePath = path.join(root, 'cache.kova');
const scannerPath = path.join(root, 'scanner.kova');
const bulkDirectory = path.join(root, 'bulk');
const bulkFiles = [];

const mainText = `package demo

import helper
import std.collections.{HashMap}

/// A documented point.
@derive(Display, Debug, Json)
pub struct Point {
    pub x: i64,
    pub y: i64,
}

/// A shape.
pub enum Shape {
    Circle(i64),
    Square { side: i64 },
}

/// A named value.
pub trait Named {
    fn name(self) -> String
}

impl Point {
    /// Sum the coordinates.
    pub fn sum(self) -> i64 {
        return self.x + self.y
    }

    /// Scale the point and shift it.
    pub fn scaled(self, factor: i64, offset: i64) -> i64 {
        return self.x * factor + offset
    }
}

impl Named for Point {
    pub fn name(self) -> String {
        return "Point"
    }
}

/// Adds two values.
pub fn pair(a: i64, b: i64) -> i64 {
    return a + b
}

/// Totals a point with the helper answer.
pub fn total(p: Point) -> i64 {
    return p.sum() + answer()
}

pub fn main() -> i64 {
    let p = Point { x: 1, y: 2 }
    let scaled = p.scaled(2, 3)
    let untyped = total(p)
    let paired = pair(1, 2)
    let text = "héllo😀"
    let part = text[0..2]
    let offset = sizeof[Point]() as i64
    let bump = move |v: i64| -> i64 { v + 1 }
    let mut counts = HashMap[String, i64].create()
    let _inserted = counts.insert("a", 1)
    for (key, value) in counts {
        assert(key != "")
        assert_msg(value > 0, "positive")
    }
    if part.len() > 0 { return untyped + paired + offset + bump(1) + scaled }
    return untyped
}
`;

const helperText = `package helper

/// Returns the answer.
pub fn answer() -> i64 { 42 }
`;
const shiftedHelperText = `package helper


/// Returns the shifted answer.
pub fn answer() -> i64 { 42 }
`;
const replacedHelperText = `package helper

pub fn externally_replaced_helper() -> i64 { 7 }
`;
const scannerText = `package scanner

let LSP_CONTEXT: Key[i64] = Key[i64] {}

pub enum Payload {
    Named { value: i64 },
}

pub fn template_with_quoted_brace() -> String {
    return f"{format("{")}"
}

pub fn after_template() -> i64 { 1 }
`;

const lintedText = `package linted

import helper

pub fn linted() -> i64 { 1 }
`;

const bulkFileCount = 64;
const bulkSymbol = 'bulk_part_63_symbol';
const cacheOpeningText = `package cache

pub fn opened_cache_symbol() -> i64 { 2 }
`;
const cacheChangedText = `package cache

pub fn changed_cache_symbol() -> i64 { 3 }
`;
const cacheSavedText = `package cache

pub fn saved_cache_symbol() -> i64 { 4 }
`;

fs.writeFileSync(mainPath, mainText);
fs.writeFileSync(helperPath, helperText);
fs.writeFileSync(lintedPath, lintedText);
fs.writeFileSync(cachePath, 'package cache\n\npub fn disk_cache_before_open() -> i64 { 1 }\n');
fs.writeFileSync(scannerPath, scannerText);
fs.mkdirSync(bulkDirectory);
for (let index = 0; index < bulkFileCount; ++index) {
    const suffix = String(index).padStart(2, '0');
    const bulkPath = path.join(bulkDirectory, `part_${suffix}.kova`);
    fs.writeFileSync(bulkPath,
        `package bulk.part_${suffix}\n\npub fn bulk_part_${suffix}_symbol(value: i64) -> i64 { return value + ${index} }\n`);
    bulkFiles.push(bulkPath);
}

const mainUri = pathToFileURL(mainPath).href;
const helperUri = pathToFileURL(helperPath).href;
const lintedUri = pathToFileURL(lintedPath).href;
const cacheUri = pathToFileURL(cachePath).href;
const bulkSymbolUri = pathToFileURL(bulkFiles[bulkFileCount - 1]).href;
const rootUri = pathToFileURL(root).href;

const client = new LspClient(compiler);
client.on('stderr', (data) => process.stderr.write(data));

function diagnosticsFor(uri, version) {
    return new Promise((resolve, reject) => {
        const clean = () => {
            clearTimeout(timer);
            client.off('notification', notification);
            client.off('failure', failed);
        };
        const failed = (error) => {
            clean();
            reject(error);
        };
        const notification = (method, params) => {
            if (method !== 'textDocument/publishDiagnostics' || params.uri !== uri || params.version !== version) return;
            clean();
            resolve(params.diagnostics);
        };
        const timer = setTimeout(() => failed(new Error('Diagnostics notification timed out')), 20000);
        client.on('notification', notification);
        client.on('failure', failed);
    });
}

function locate(text, needle, { occurrence = 0, within = needle, offset = 0 } = {}) {
    let index = -1;
    for (let i = 0; i <= occurrence; ++i) index = text.indexOf(within, index + 1);
    assert.ok(index >= 0, `missing ${JSON.stringify(needle)}`);
    const at = index + offset;
    const before = text.slice(0, at);
    return {
        position: { line: before.split('\n').length - 1, character: at - before.lastIndexOf('\n') - 1 },
        index: at
    };
}

function rangeOf(text, needle, options) {
    const start = locate(text, needle, options);
    return {
        start: start.position,
        end: { line: start.position.line, character: start.position.character + needle.length }
    };
}

function assertRange(value, label) {
    assert.ok(value && value.start && value.end, `${label} is missing a range`);
    assert.ok(value.start.line <= value.end.line, `${label} has an inverted line range`);
    if (value.start.line === value.end.line)
        assert.ok(value.start.character <= value.end.character, `${label} has an inverted character range`);
}

function assertContained(symbol, label) {
    const outer = symbol.range;
    const inner = symbol.selectionRange;
    assertRange(outer, `${label} range`);
    assertRange(inner, `${label} selectionRange`);
    const startsInside = inner.start.line > outer.start.line ||
        (inner.start.line === outer.start.line && inner.start.character >= outer.start.character);
    const endsInside = inner.end.line < outer.end.line ||
        (inner.end.line === outer.end.line && inner.end.character <= outer.end.character);
    assert.ok(startsInside && endsInside, `${label} selectionRange must be contained in range`);
    for (const child of symbol.children ?? []) assertContained(child, `${label}.${child.name}`);
}

let exit;
try {
    const initialized = await client.initialize({
        rootUri,
        workspaceFolders: [{ name: 'lsp demo', uri: rootUri }]
    });
    assert.equal(initialized.serverInfo.name, 'kovar');
    assert.equal(initialized.serverInfo.version, '0.3.0');
    assert.equal(initialized.capabilities.positionEncoding, 'utf-16');
    const capabilities = initialized.capabilities;
    assert.deepEqual(capabilities.textDocumentSync, {
        openClose: true,
        change: 1,
        save: { includeText: false }
    });
    for (const name of ['hoverProvider', 'definitionProvider', 'referencesProvider', 'documentSymbolProvider',
        'workspaceSymbolProvider', 'inlayHintProvider', 'documentFormattingProvider']) {
        assert.equal(capabilities[name], true, `${name} must be advertised`);
    }
    assert.deepEqual(capabilities.completionProvider.triggerCharacters, ['.', ':']);
    assert.deepEqual(capabilities.signatureHelpProvider.triggerCharacters, ['(', ',']);
    assert.equal(capabilities.renameProvider.prepareProvider, true);
    assert.ok(capabilities.codeActionProvider.codeActionKinds.includes('quickfix'));
    assert.deepEqual(capabilities.semanticTokensProvider.legend.tokenTypes, [
        'namespace', 'type', 'struct', 'enum', 'interface', 'function', 'method', 'parameter',
        'variable', 'property', 'keyword', 'string', 'number', 'comment', 'operator', 'decorator'
    ]);
    assert.deepEqual(capabilities.semanticTokensProvider.legend.tokenModifiers, [
        'declaration', 'readonly', 'defaultLibrary', 'deprecated'
    ]);

    const coldLowHitStarted = performance.now();
    const coldLowHit = await client.request('workspace/symbol', {
        query: 'qzxqzx_e2e_no_such_symbol_9377'
    }, 5000);
    const coldLowHitMs = performance.now() - coldLowHitStarted;
    assert.deepEqual(coldLowHit, []);
    assert.ok(coldLowHitMs <= 5000,
        `cold zero-hit workspace/symbol took ${coldLowHitMs.toFixed(1)} ms`);

    fs.writeFileSync(helperPath, shiftedHelperText);
    const shiftedHelper = await client.request('workspace/symbol', { query: 'answer' }, 5000);
    assert.equal(shiftedHelper.length, 1, JSON.stringify(shiftedHelper));
    assert.equal(shiftedHelper[0].location.uri, helperUri);
    assert.deepEqual(shiftedHelper[0].location.range.start,
        locate(shiftedHelperText, 'pub fn answer', { offset: 7 }).position,
        'workspace/symbol reused offsets from a stale disk snapshot');

    fs.writeFileSync(helperPath, replacedHelperText);
    assert.deepEqual(await client.request('workspace/symbol', { query: 'answer' }, 5000), [],
        'workspace/symbol retained a declaration from a replaced disk file');
    const replacedHelper = await client.request('workspace/symbol', {
        query: 'externally_replaced_helper'
    }, 5000);
    assert.equal(replacedHelper.length, 1, JSON.stringify(replacedHelper));
    assert.equal(replacedHelper[0].location.uri, helperUri);

    fs.rmSync(helperPath);
    assert.deepEqual(await client.request('workspace/symbol', {
        query: 'externally_replaced_helper'
    }, 5000), [], 'workspace/symbol retained a declaration from a deleted disk file');
    fs.writeFileSync(helperPath, helperText);
    assert.equal((await client.request('workspace/symbol', { query: 'answer' }, 5000)).length, 1);

    for (const [query, name] of [
        ['demo.Point.sum', 'sum'],
        ['demo.Shape.Square.side', 'side'],
        ['scanner.LSP_CONTEXT', 'LSP_CONTEXT'],
        ['scanner.Payload.Named.value', 'value'],
        ['scanner.after_template', 'after_template']
    ]) {
        const matches = await client.request('workspace/symbol', { query }, 5000);
        assert.equal(matches.length, 1, `${query}: ${JSON.stringify(matches)}`);
        assert.equal(matches[0].name, name);
    }

    const bulkHit = await client.request('workspace/symbol', { query: bulkSymbol }, 5000);
    assert.equal(bulkHit.length, 1, JSON.stringify(bulkHit));
    assert.equal(bulkHit[0].name, bulkSymbol);
    assert.equal(bulkHit[0].location.uri, bulkSymbolUri);
    fs.rmSync(bulkDirectory, { recursive: true, force: true });

    const invalidUri = 'untitled:invalid';
    assert.deepEqual(await client.request('textDocument/semanticTokens/full', {
        textDocument: { uri: invalidUri }
    }), { data: [] });
    for (const method of ['textDocument/hover', 'textDocument/prepareRename',
        'textDocument/signatureHelp', 'textDocument/definition', 'textDocument/rename']) {
        assert.equal(await client.request(method, { textDocument: { uri: invalidUri } }), null, method);
    }
    for (const method of ['textDocument/references', 'textDocument/completion',
        'textDocument/documentSymbol', 'textDocument/codeAction', 'textDocument/inlayHint',
        'textDocument/formatting']) {
        assert.deepEqual(await client.request(method, { textDocument: { uri: invalidUri } }), [], method);
    }
    await assert.rejects(client.request('textDocument/notReal', {
        textDocument: { uri: invalidUri }
    }), (error) => error.code === -32601);

    const openedHelper = diagnosticsFor(helperUri, 1);
    client.notify('textDocument/didOpen', {
        textDocument: { uri: helperUri, languageId: 'kovar', version: 1, text: helperText }
    });
    assert.deepEqual(await openedHelper, []);

    const openedMain = diagnosticsFor(mainUri, 1);
    client.notify('textDocument/didOpen', {
        textDocument: { uri: mainUri, languageId: 'kovar', version: 1, text: mainText }
    });
    assert.deepEqual(await openedMain, [], 'clean Kovar v0.3 code must have no diagnostics');

    const openedLinted = diagnosticsFor(lintedUri, 1);
    client.notify('textDocument/didOpen', {
        textDocument: { uri: lintedUri, languageId: 'kovar', version: 1, text: lintedText }
    });
    const lintedDiagnostics = await openedLinted;
    assert.ok(lintedDiagnostics.some((item) =>
        item.severity === 2 && item.code === 'W0101' && /unused import/.test(item.message)),
        `expected an unused-import lint: ${JSON.stringify(lintedDiagnostics)}`);

    const openedCache = diagnosticsFor(cacheUri, 1);
    client.notify('textDocument/didOpen', {
        textDocument: { uri: cacheUri, languageId: 'kovar', version: 1, text: cacheOpeningText }
    });
    assert.deepEqual(await openedCache, []);
    const diskOnly = await client.request('workspace/symbol', { query: 'disk_cache_before_open' });
    assert.deepEqual(diskOnly, [], 'didOpen did not invalidate the workspace symbol index');
    const openedCacheSymbol = await client.request('workspace/symbol', { query: 'opened_cache_symbol' });
    assert.equal(openedCacheSymbol.length, 1, JSON.stringify(openedCacheSymbol));

    const changedCache = diagnosticsFor(cacheUri, 2);
    client.notify('textDocument/didChange', {
        textDocument: { uri: cacheUri, version: 2 },
        contentChanges: [{ text: cacheChangedText }]
    });
    assert.deepEqual(await changedCache, []);
    const staleOpened = await client.request('workspace/symbol', { query: 'opened_cache_symbol' });
    assert.deepEqual(staleOpened, [], 'didChange did not invalidate the workspace symbol index');
    const changedCacheSymbol = await client.request('workspace/symbol', { query: 'changed_cache_symbol' });
    assert.equal(changedCacheSymbol.length, 1, JSON.stringify(changedCacheSymbol));

    client.notify('textDocument/didSave', {
        textDocument: { uri: cacheUri },
        text: cacheSavedText
    });
    const staleChanged = await client.request('workspace/symbol', { query: 'changed_cache_symbol' });
    assert.deepEqual(staleChanged, [], 'didSave did not invalidate the workspace symbol index');
    const savedCacheSymbol = await client.request('workspace/symbol', { query: 'saved_cache_symbol' });
    assert.equal(savedCacheSymbol.length, 1, JSON.stringify(savedCacheSymbol));

    const broken = diagnosticsFor(mainUri, 2);
    client.notify('textDocument/didChange', {
        textDocument: { uri: mainUri, version: 2 },
        contentChanges: [{ text: 'package demo\npub fn broken( {\n' }]
    });
    const errors = await broken;
    assert.ok(errors.some((item) => item.severity === 1 && /^E0/.test(item.code)),
        `expected a Stage-1 syntax error: ${JSON.stringify(errors)}`);
    const repaired = diagnosticsFor(mainUri, 3);
    client.notify('textDocument/didChange', {
        textDocument: { uri: mainUri, version: 3 },
        contentChanges: [{ text: mainText }]
    });
    assert.deepEqual(await repaired, []);

    const structHover = await client.request('textDocument/hover', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'pub struct Point', { offset: 11 }).position
    });
    assert.match(structHover.contents.value, /struct Point/);
    assert.match(structHover.contents.value, /A documented point\./);

    const functionHover = await client.request('textDocument/hover', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'pub fn total', { offset: 7 }).position
    });
    assert.match(functionHover.contents.value, /fn total\(p: Point\) -> i64/);
    assert.match(functionHover.contents.value, /Totals a point/);

    const localHover = await client.request('textDocument/hover', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'return untyped', { offset: 7, occurrence: 1 }).position
    });
    assert.match(localHover.contents.value, /untyped: i64/);

    const localDefinition = await client.request('textDocument/definition', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'total(p)', { offset: 6 }).position
    });
    assert.equal(localDefinition.uri, mainUri);
    assert.deepEqual(localDefinition.range.start, locate(mainText, 'let p = Point', { offset: 4 }).position);

    const crossFileDefinition = await client.request('textDocument/definition', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'p.sum() + answer()', { offset: 11 }).position
    });
    assert.equal(crossFileDefinition.uri, helperUri);
    assert.deepEqual(crossFileDefinition.range.start, locate(helperText, 'pub fn answer', { offset: 7 }).position);

    const totalReferences = await client.request('textDocument/references', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'pub fn total', { offset: 7 }).position,
        context: { includeDeclaration: true }
    });
    assert.equal(totalReferences.length, 2, JSON.stringify(totalReferences));
    assert.ok(totalReferences.every((item) => item.uri === mainUri));
    assert.deepEqual(totalReferences[0].range.start, locate(mainText, 'pub fn total', { offset: 7 }).position);
    const callReferences = await client.request('textDocument/references', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'pub fn total', { offset: 7 }).position,
        context: { includeDeclaration: false }
    });
    assert.equal(callReferences.length, 1);
    assert.deepEqual(callReferences[0].range.start, locate(mainText, 'total(p)').position);

    const memberPoint = locate(mainText, 'p.sum()', { offset: 2 }).position;
    const members = await client.request('textDocument/completion', {
        textDocument: { uri: mainUri },
        position: memberPoint,
        context: { triggerKind: 2, triggerCharacter: '.' }
    });
    const memberLabels = members.map((item) => item.label);
    assert.ok(memberLabels.includes('sum'), JSON.stringify(memberLabels));
    assert.ok(memberLabels.includes('scaled') && memberLabels.includes('name'), JSON.stringify(memberLabels));
    assert.ok(memberLabels.includes('x') && memberLabels.includes('y'));
    assert.equal(members.find((item) => item.label === 'sum').kind, 2);

    const scoped = await client.request('textDocument/completion', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'total(p)', { offset: 3 }).position,
        context: { triggerKind: 1 }
    });
    const scopedLabels = scoped.map((item) => item.label);
    for (const label of ['total', 'Point', 'fn', 'i64']) assert.ok(scopedLabels.includes(label), label);

    const sumHelp = await client.request('textDocument/signatureHelp', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'p.sum()', { offset: 6 }).position
    });
    assert.match(sumHelp.signatures[0].label, /fn sum\(self: Point\) -> i64/);
    assert.equal(sumHelp.activeParameter, 0);

    const pairHelp = await client.request('textDocument/signatureHelp', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'pair(1, 2)', { offset: 7 }).position
    });
    assert.match(pairHelp.signatures[0].label, /fn pair\(a: i64, b: i64\) -> i64/);
    assert.deepEqual(pairHelp.signatures[0].parameters.map((item) => item.label), ['a: i64', 'b: i64']);
    assert.equal(pairHelp.activeParameter, 1);

    const scaledHelp = await client.request('textDocument/signatureHelp', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'p.scaled(2, 3)', { offset: 12 }).position
    });
    assert.deepEqual(scaledHelp.signatures[0].parameters.map((item) => item.label),
        ['factor: i64', 'offset: i64']);
    assert.equal(scaledHelp.activeParameter, 1);

    const symbols = await client.request('textDocument/documentSymbol', { textDocument: { uri: mainUri } });
    for (const symbol of symbols) assertContained(symbol, symbol.name);
    const point = symbols.find((item) => item.name === 'Point');
    assert.ok(point && point.kind === 23, JSON.stringify(symbols.map((item) => [item.name, item.kind])));
    assert.deepEqual(point.children.map((item) => item.name), ['x', 'y']);
    const impl = symbols.find((item) => item.name === 'Point' && item.kind === 5);
    assert.ok(impl && impl.children.some((item) => item.name === 'sum'));
    const shape = symbols.find((item) => item.name === 'Shape' && item.kind === 10);
    assert.deepEqual(shape.children.map((item) => item.name), ['Circle', 'Square']);
    assert.deepEqual(shape.children.find((item) => item.name === 'Square').children.map((item) => item.name),
        ['side']);
    const trait = symbols.find((item) => item.name === 'Named' && item.kind === 11);
    assert.ok(trait && trait.children.some((item) => item.name === 'name'));
    assert.ok(symbols.some((item) => item.name === 'total' && item.kind === 12));

    const workspace = await client.request('workspace/symbol', { query: 'total' });
    assert.ok(workspace.some((item) => item.name === 'total' && item.location.uri === mainUri));
    const workspacePoint = await client.request('workspace/symbol', { query: 'Point' });
    assert.ok(workspacePoint.some((item) => item.name === 'Point' && item.location.uri === mainUri));

    const prepared = await client.request('textDocument/prepareRename', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'pub fn total', { offset: 7 }).position
    });
    assert.equal(prepared.placeholder, 'total');
    assert.deepEqual(prepared.range.start, locate(mainText, 'pub fn total', { offset: 7 }).position);

    const renamed = await client.request('textDocument/rename', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'pub fn total', { offset: 7 }).position,
        newName: 'sum_total'
    });
    const mainEdits = renamed.changes[mainUri];
    assert.equal(mainEdits.length, 2, JSON.stringify(renamed));
    assert.ok(mainEdits.every((item) => item.newText === 'sum_total'));
    for (const edit of mainEdits) assertRange(edit.range, 'rename edit range');
    const editStarts = mainEdits.map((item) => item.range.start).sort((a, b) => a.line - b.line);
    assert.deepEqual(editStarts, [
        locate(mainText, 'pub fn total', { offset: 7 }).position,
        locate(mainText, 'total(p)').position
    ]);
    await assert.rejects(client.request('textDocument/rename', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'impl Point', { offset: 1 }).position,
        newName: 'RenamedPoint'
    }), (error) => error.code === -32600);
    await assert.rejects(client.request('textDocument/rename', {
        textDocument: { uri: mainUri },
        position: locate(mainText, 'pub fn sum(self)', { offset: 11 }).position,
        newName: 'receiver'
    }), (error) => error.code === -32600);

    const actions = await client.request('textDocument/codeAction', {
        textDocument: { uri: lintedUri },
        range: {
            start: { line: 0, character: 0 },
            end: { line: 5, character: 0 }
        },
        context: { diagnostics: lintedDiagnostics }
    });
    const quickfix = actions.find((item) => item.kind === 'quickfix' &&
        /Remove unused import/.test(item.title));
    assert.ok(quickfix, JSON.stringify(actions));
    const fixEdits = quickfix.edit.changes[lintedUri];
    assert.equal(fixEdits.length, 1);
    assert.equal(fixEdits[0].newText, '');
    assert.deepEqual(fixEdits[0].range.start, { line: 2, character: 0 });

    const tokens = await client.request('textDocument/semanticTokens/full', { textDocument: { uri: mainUri } });
    assert.ok(Array.isArray(tokens.data) && tokens.data.length > 0);
    assert.equal(tokens.data.length % 5, 0);
    const tokenTypes = new Set();
    for (let i = 0; i < tokens.data.length; i += 5) tokenTypes.add(tokens.data[i + 3]);
    for (const type of [2, 5, 10, 11, 12, 15]) assert.ok(tokenTypes.has(type), `missing token type ${type}`);

    const hints = await client.request('textDocument/inlayHint', {
        textDocument: { uri: mainUri },
        range: { start: { line: 0, character: 0 }, end: locate(mainText, 'return untyped', { occurrence: 1 }).position }
    });
    const untypedHint = hints.find((item) => item.label === ': i64' &&
        item.position.line === locate(mainText, 'let untyped =').position.line);
    assert.ok(untypedHint, JSON.stringify(hints));

    const formatted = await client.request('textDocument/formatting', {
        textDocument: { uri: mainUri },
        options: { tabSize: 4, insertSpaces: true }
    });
    assert.equal(formatted.length, 1);
    assert.notEqual(formatted[0].newText, mainText);
    assert.ok(formatted[0].newText.indexOf('import std.collections.{HashMap}') <
        formatted[0].newText.indexOf('import helper'));

    const closedLinted = diagnosticsFor(lintedUri, 1);
    client.notify('textDocument/didClose', { textDocument: { uri: lintedUri } });
    assert.deepEqual(await closedLinted, []);
} finally {
    exit = await client.stop();
    fs.rmSync(root, { recursive: true, force: true });
}

assert.deepEqual(exit, { code: 0, signal: null });
assert.equal(client.failure, undefined);
console.log(`Kovar LSP stdio test passed: 13 capabilities, ${bulkFileCount}-file workspace index, and invalidation verified`);
