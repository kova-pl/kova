#!/usr/bin/env node

import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {EventEmitter} from 'node:events';
import fs from 'node:fs';
import path from 'node:path';
import {performance} from 'node:perf_hooks';
import {fileURLToPath, pathToFileURL} from 'node:url';

const HEADER_LIMIT = 8192;
const BODY_LIMIT = 64 * 1024 * 1024;
const DEFAULT_LOW_HIT_QUERY = 'qzxqzx_b13_no_such_symbol_9377';
const DEFAULT_LOW_HIT_BUDGET_MS = 5000;

function parseArgs(argv) {
    const options = {};
    for (let index = 0; index < argv.length; ++index) {
        const token = argv[index];
        if (!token.startsWith('--')) throw new Error(`unexpected argument: ${token}`);
        const key = token.slice(2);
        const value = argv[index + 1];
        if (value === undefined || value.startsWith('--')) throw new Error(`missing value for --${key}`);
        options[key] = value;
        ++index;
    }
    return options;
}

function required(options, name) {
    if (options[name] === undefined || options[name] === '') throw new Error(`missing --${name}`);
    return options[name];
}

function integerOption(options, name, fallback, {minimum = 0} = {}) {
    const raw = options[name];
    if (raw === undefined) return fallback;
    const value = Number(raw);
    if (!Number.isSafeInteger(value) || value < minimum) throw new Error(`invalid --${name}: ${raw}`);
    return value;
}

function countWorkspaceFiles(root) {
    let count = 0;
    const pending = [root];
    while (pending.length > 0) {
        const directory = pending.pop();
        for (const entry of fs.readdirSync(directory, {withFileTypes: true})) {
            if (entry.isDirectory()) {
                if (!['.git', 'build', 'keel-out', '.keel-cache', 'node_modules', 'target', '.venv', 'dist']
                    .includes(entry.name)) pending.push(path.join(directory, entry.name));
            } else if (entry.isFile() && entry.name.endsWith('.keel')) {
                ++count;
            }
        }
    }
    return count;
}

function workspacePackageFiles(root) {
    const files = [];
    const pending = [root];
    while (pending.length > 0) {
        const directory = pending.pop();
        for (const entry of fs.readdirSync(directory, {withFileTypes: true})) {
            if (entry.isDirectory()) {
                if (!['.git', 'build', 'keel-out', '.keel-cache', 'node_modules', 'target', '.venv', 'dist']
                    .includes(entry.name)) pending.push(path.join(directory, entry.name));
            } else if (entry.isFile()) {
                const match = /^pkg(\d+)\.keel$/.exec(entry.name);
                if (match) {
                    files.push({
                        file: path.join(directory, entry.name),
                        index: Number(match[1]),
                    });
                }
            }
        }
    }
    files.sort((left, right) => left.index - right.index);
    return files.map(({file}) => file);
}

function workspaceCoverageProbes(root) {
    const files = workspacePackageFiles(root);
    assert.ok(files.length > 0, 'generated workspace contains no package files');
    const indexes = [...new Set([0, Math.floor((files.length - 1) / 2), files.length - 1])];
    return indexes.map((index) => {
        const file = files[index];
        const text = fs.readFileSync(file, 'utf8');
        const match = /\bpub fn (p\d+_mix)\(/.exec(text);
        assert.ok(match, `package file has no unique coverage declaration: ${file}`);
        return {
            file,
            text,
            packageName: path.basename(file, '.keel'),
            declaration: match[1],
        };
    });
}

function locate(text, needle, {occurrence = 0, offset = 0, from = 0} = {}) {
    let index = from - 1;
    for (let current = 0; current <= occurrence; ++current) {
        index = text.indexOf(needle, index + 1);
    }
    assert.ok(index >= 0, `missing benchmark marker ${JSON.stringify(needle)}`);
    const at = index + offset;
    const before = text.slice(0, at);
    return {
        position: {
            line: before.split('\n').length - 1,
            character: at - before.lastIndexOf('\n') - 1,
        },
        index: at,
    };
}

function summarize(samples) {
    assert.ok(samples.length > 0, 'latency summary requires at least one sample');
    const sorted = [...samples].sort((left, right) => left - right);
    const percentile = (fraction) => sorted[Math.max(0, Math.ceil(fraction * sorted.length) - 1)];
    return {
        samples_ms: samples,
        p50_ms: percentile(0.50),
        p95_ms: percentile(0.95),
        p99_ms: percentile(0.99),
        min_ms: sorted[0],
        max_ms: sorted[sorted.length - 1],
        mean_ms: samples.reduce((total, value) => total + value, 0) / samples.length,
    };
}

class LspClient extends EventEmitter {
    constructor(executable, {cwd, timeoutMs}) {
        super();
        this.timeoutMs = timeoutMs;
        this.nextId = 1;
        this.pending = new Map();
        this.buffer = Buffer.alloc(0);
        this.contentLength = undefined;
        this.failure = undefined;
        this.status = undefined;
        this.stopping = false;
        this.child = spawn(executable, ['lsp'], {
            cwd,
            stdio: 'pipe',
            windowsHide: true,
        });
        this.exited = new Promise((resolve) => {
            this.child.once('close', (code, signal) => {
                this.status = {code, signal};
                if (!this.stopping || this.pending.size > 0) {
                    this.fail(new Error(`keelc lsp exited (${signal ?? code})`));
                }
                resolve(this.status);
            });
        });
        this.child.on('error', (error) => this.fail(error));
        this.child.stdin.on('error', (error) => this.fail(error));
        this.child.stdout.on('data', (chunk) => this.read(chunk));
        this.child.stdout.on('error', (error) => this.fail(error));
        this.child.stderr.setEncoding('utf8');
        this.child.stderr.on('data', (data) => process.stderr.write(data));
    }

    async initialize(params = {}) {
        const initialized = await this.request('initialize', {
            processId: process.pid,
            rootUri: null,
            capabilities: {general: {positionEncodings: ['utf-16']}},
            ...params,
        });
        this.notify('initialized', {});
        return initialized;
    }

    request(method, params, timeoutMs = this.timeoutMs) {
        if (this.failure || this.status) {
            return Promise.reject(this.failure ?? new Error('keelc lsp has stopped'));
        }
        const id = this.nextId++;
        return new Promise((resolve, reject) => {
            const timer = setTimeout(() => {
                this.pending.delete(id);
                reject(new Error(`LSP request timed out after ${timeoutMs} ms: ${method}`));
            }, timeoutMs);
            this.pending.set(id, {resolve, reject, timer});
            try {
                this.send({id, method, params});
            } catch (error) {
                this.fail(error);
            }
        });
    }

    notify(method, params) {
        if (this.failure || this.status) return;
        try {
            this.send({method, params});
        } catch (error) {
            this.fail(error);
        }
    }

    send(message) {
        const body = Buffer.from(JSON.stringify({jsonrpc: '2.0', ...message}), 'utf8');
        if (body.length > BODY_LIMIT) throw new Error('LSP message exceeds the size limit');
        this.child.stdin.write(Buffer.concat([
            Buffer.from(`Content-Length: ${body.length}\r\n\r\n`, 'ascii'),
            body,
        ]));
    }

    read(chunk) {
        if (this.failure) return;
        this.buffer = this.buffer.length === 0 ? chunk : Buffer.concat([this.buffer, chunk]);
        try {
            for (;;) {
                if (this.contentLength === undefined) {
                    const boundary = this.buffer.indexOf('\r\n\r\n');
                    if (boundary === -1 && this.buffer.length <= HEADER_LIMIT) return;
                    if (boundary === -1 || boundary + 4 > HEADER_LIMIT) {
                        throw new Error('Oversized LSP message header');
                    }
                    const header = this.buffer.toString('ascii', 0, boundary);
                    const lengths = Array.from(header.matchAll(/^content-length:[ \t]*(\d+)[ \t]*$/gim));
                    const size = Number(lengths[0]?.[1]);
                    if (lengths.length !== 1 || !Number.isSafeInteger(size) || size <= 0 || size > BODY_LIMIT) {
                        throw new Error('Invalid LSP Content-Length');
                    }
                    this.contentLength = size;
                    this.buffer = this.buffer.subarray(boundary + 4);
                }
                if (this.buffer.length < this.contentLength) return;
                const body = this.buffer.toString('utf8', 0, this.contentLength);
                this.buffer = this.buffer.subarray(this.contentLength);
                this.contentLength = undefined;
                this.receive(JSON.parse(body));
            }
        } catch (error) {
            this.fail(error);
        }
    }

    receive(message) {
        if (message?.jsonrpc !== '2.0' || Array.isArray(message)) {
            throw new Error('Invalid LSP response');
        }
        if (typeof message.method === 'string') {
            if (Object.hasOwn(message, 'id')) {
                this.send({id: message.id, error: {code: -32601, message: 'Method not found'}});
            } else {
                this.emit('notification', message.method, message.params);
            }
            return;
        }
        const request = this.pending.get(message.id);
        if (request === undefined) return;
        this.pending.delete(message.id);
        clearTimeout(request.timer);
        if (message.error) {
            const error = new Error(message.error.message);
            error.code = message.error.code;
            request.reject(error);
        } else {
            request.resolve(message.result);
        }
    }

    fail(error) {
        if (this.failure) return;
        this.failure = error;
        for (const {reject, timer} of this.pending.values()) {
            clearTimeout(timer);
            reject(error);
        }
        this.pending.clear();
        if (!this.status) this.child.kill();
        this.emit('failure', error);
    }

    stop() {
        this.stopping = true;
        return this.stopGracefully();
    }

    async stopGracefully() {
        if (this.status || this.failure) return this.exited;
        let timer;
        try {
            await this.request('shutdown', undefined, 5000);
            this.notify('exit');
            this.child.stdin.end();
            return await Promise.race([
                this.exited,
                new Promise((_, reject) => {
                    timer = setTimeout(() => reject(new Error('LSP exit timed out')), 5000);
                }),
            ]);
        } catch (error) {
            this.fail(error);
            return this.exited;
        } finally {
            clearTimeout(timer);
        }
    }
}

function diagnosticsFor(client, uri, version, timeoutMs) {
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
            if (method !== 'textDocument/publishDiagnostics' || params.uri !== uri ||
                params.version !== version) return;
            clean();
            resolve(params.diagnostics);
        };
        const timer = setTimeout(() => {
            failed(new Error(`diagnostics notification timed out after ${timeoutMs} ms`));
        }, timeoutMs);
        client.on('notification', notification);
        client.on('failure', failed);
    });
}

function hoverText(result) {
    if (typeof result === 'string') return result;
    if (Array.isArray(result)) return result.map(hoverText).join('\n');
    if (result && typeof result === 'object') {
        if (typeof result.value === 'string') return result.value;
        if (typeof result.contents === 'string') return result.contents;
        if (result.contents !== undefined) return hoverText(result.contents);
    }
    return '';
}

function locationFrom(result) {
    const location = Array.isArray(result) ? result[0] : result;
    assert.ok(location && typeof location === 'object', 'definition returned no location');
    return {
        uri: location.uri ?? location.targetUri,
        range: location.range ?? location.targetSelectionRange ?? location.targetRange,
    };
}

function canonicalUriPath(uri, label) {
    assert.equal(typeof uri, 'string', `${label} has no file URI`);
    assert.ok(uri.startsWith('file:'), `${label} is not a file URI: ${uri}`);
    let filePath;
    try {
        filePath = fileURLToPath(uri);
    } catch (error) {
        assert.fail(`${label} is not a valid file URI: ${uri}: ${error.message}`);
    }
    try {
        return fs.realpathSync(filePath);
    } catch (error) {
        assert.fail(`${label} does not resolve to a file: ${filePath}: ${error.message}`);
    }
}

async function measureQuery(client, method, params, iterations, validate) {
    const samples = [];
    for (let index = 0; index < iterations; ++index) {
        const started = performance.now();
        const result = await client.request(method, params);
        samples.push(performance.now() - started);
        validate(result);
    }
    return summarize(samples);
}

async function verifyWorkspaceCoverage(client, workspace, timeoutMs) {
    const coverage = [];
    for (const probe of workspaceCoverageProbes(workspace)) {
        const matches = await client.request(
            'workspace/symbol',
            {query: probe.declaration},
            timeoutMs,
        );
        const declarations = matches.filter((symbol) => symbol.name === probe.declaration);
        assert.equal(declarations.length, 1,
            `workspace/symbol omitted ${probe.declaration} from ${probe.packageName}: ${JSON.stringify(matches)}`);
        const symbol = declarations[0];
        assert.equal(
            canonicalUriPath(symbol.location?.uri, `${probe.packageName} coverage symbol`),
            fs.realpathSync(probe.file),
        );
        assert.deepEqual(
            symbol.location?.range?.start,
            locate(probe.text, `pub fn ${probe.declaration}`, {offset: 'pub fn '.length}).position,
        );
        coverage.push({
            package: probe.packageName,
            symbol: probe.declaration,
            file: path.relative(workspace, probe.file).split(path.sep).join('/'),
        });
    }
    return coverage;
}

async function runSession({
    keelc, workspace, filePath, definitionFile, prefix, iterations, timeoutMs,
    lowHitQuery, lowHitBudgetMs,
}) {
    const rootUri = pathToFileURL(fs.realpathSync(workspace)).href;
    const fileUri = pathToFileURL(fs.realpathSync(filePath)).href;
    const definitionUri = pathToFileURL(fs.realpathSync(definitionFile)).href;
    const definitionPath = canonicalUriPath(definitionUri, 'expected definition target');
    const text = fs.readFileSync(filePath, 'utf8');
    const definitionText = fs.readFileSync(definitionFile, 'utf8');
    const diagnostics = [];
    let client;
    const started = performance.now();
    try {
        client = new LspClient(keelc, {cwd: workspace, timeoutMs});
        const initialized = await client.initialize({
            rootUri,
            workspaceFolders: [{name: path.basename(workspace), uri: rootUri}],
        });
        const initializeMs = performance.now() - started;
        assert.equal(initialized.serverInfo?.name, 'keelc');
        assert.equal(initialized.capabilities?.positionEncoding, 'utf-16');
        assert.equal(initialized.capabilities?.completionProvider?.resolveProvider, false);
        assert.equal(initialized.capabilities?.definitionProvider, true);
        assert.equal(initialized.capabilities?.hoverProvider, true);

        const lowHitStarted = performance.now();
        const lowHitSymbols = await client.request(
            'workspace/symbol',
            {query: lowHitQuery},
            Math.max(lowHitBudgetMs, 1000),
        );
        const lowHitMs = performance.now() - lowHitStarted;
        assert.deepEqual(lowHitSymbols, [],
            `low-hit workspace/symbol returned matches for ${JSON.stringify(lowHitQuery)}`);
        assert.ok(lowHitMs <= lowHitBudgetMs,
            `low-hit workspace/symbol took ${lowHitMs.toFixed(1)} ms, budget is ${lowHitBudgetMs} ms`);

        const coverageStarted = performance.now();
        const packageCoverage = await verifyWorkspaceCoverage(client, workspace, timeoutMs);
        const packageCoverageMs = performance.now() - coverageStarted;

        const workspaceStarted = performance.now();
        const symbols = await client.request('workspace/symbol', {query: 'secret_bias'}, timeoutMs);
        const workspaceSymbolMs = performance.now() - workspaceStarted;
        assert.ok(Array.isArray(symbols) && symbols.length > 0, 'workspace/symbol returned no symbols');
        assert.ok(
            symbols.every((symbol) => typeof symbol.name === 'string' && symbol.name.includes('secret_bias')),
            `workspace/symbol returned symbols that do not match the query: ${JSON.stringify(symbols.map((symbol) => symbol.name))}`,
        );
        const startupMs = performance.now() - started;

        const openStarted = performance.now();
        const published = diagnosticsFor(client, fileUri, 1, timeoutMs);
        client.notify('textDocument/didOpen', {
            textDocument: {uri: fileUri, languageId: 'keel', version: 1, text},
        });
        const opened = await published;
        const didOpenMs = performance.now() - openStarted;
        assert.deepEqual(opened, [], `clean benchmark package produced diagnostics: ${JSON.stringify(opened)}`);

        const memberAccess = locate(text, 'lsp_state.total', {offset: 'lsp_state.'.length});
        const call = locate(text, `let doubled = ${prefix}_value(total)`, {
            offset: 'let doubled = '.length,
        });
        const declaration = locate(definitionText, `pub fn ${prefix}_value`, {
            offset: 'pub fn '.length,
        });
        const hover = locate(text, 'let lsp_state', {offset: 'let '.length});

        const completion = await measureQuery(
            client,
            'textDocument/completion',
            {
                textDocument: {uri: fileUri},
                position: memberAccess.position,
                context: {triggerKind: 2, triggerCharacter: '.'},
            },
            iterations,
            (result) => {
                assert.ok(Array.isArray(result) && result.length > 0, 'completion returned no items');
                const labels = result.map((item) => item.label);
                assert.ok(labels.includes('total'), `completion omitted total: ${JSON.stringify(labels)}`);
                assert.ok(labels.includes('count'), `completion omitted count: ${JSON.stringify(labels)}`);
            },
        );

        const definition = await measureQuery(
            client,
            'textDocument/definition',
            {textDocument: {uri: fileUri}, position: call.position},
            iterations,
            (result) => {
                const location = locationFrom(result);
                const actualPath = canonicalUriPath(location.uri, 'definition target');
                assert.equal(actualPath, definitionPath,
                    'definition target URI is not the expected package file');
                assert.ok(location.range?.start, 'definition target has no start position');
                assert.deepEqual(location.range.start, declaration.position,
                    'definition target does not point at the declaration');
            },
        );

        const hoverResult = await measureQuery(
            client,
            'textDocument/hover',
            {textDocument: {uri: fileUri}, position: hover.position},
            iterations,
            (result) => {
                const value = hoverText(result);
                assert.ok(value.trim().length > 0, 'hover returned empty contents');
            },
        );

        diagnostics.push({
            initialize_ms: initializeMs,
            workspace_symbol_low_hit_ms: lowHitMs,
            workspace_symbol_package_coverage_ms: packageCoverageMs,
            workspace_symbol_ms: workspaceSymbolMs,
            startup_ms: startupMs,
            did_open_ms: didOpenMs,
            completion,
            definition,
            hover: hoverResult,
            workspace_symbol_low_hit_count: lowHitSymbols.length,
            workspace_symbol_count: symbols.length,
            workspace_symbol_package_coverage: packageCoverage,
        });
    } finally {
        if (client) {
            const status = await client.stop();
            if (client.failure) throw client.failure;
            assert.deepEqual(status, {code: 0, signal: null}, 'keelc lsp did not exit cleanly');
        }
    }
    return diagnostics[0];
}

function collect(sessions, key) {
    return sessions.map((session) => session[key]);
}

function collectQuery(sessions, key) {
    return summarize(sessions.flatMap((session) => session[key].samples_ms));
}

async function main() {
    const options = parseArgs(process.argv.slice(2));
    const keelc = path.resolve(required(options, 'keelc'));
    const workspace = path.resolve(required(options, 'workspace'));
    const filePath = path.resolve(required(options, 'file'));
    const definitionFile = path.resolve(required(options, 'definition-file'));
    const prefix = required(options, 'prefix');
    const sessions = integerOption(options, 'sessions', 1, {minimum: 1});
    const warmupSessions = integerOption(options, 'warmup-sessions', 0, {minimum: 0});
    const iterations = integerOption(options, 'iterations', 20, {minimum: 1});
    const timeoutMs = integerOption(options, 'timeout-ms', 300000, {minimum: 1000});
    const lowHitQuery = options['low-hit-query'] ?? DEFAULT_LOW_HIT_QUERY;
    const lowHitBudgetMs = integerOption(
        options,
        'low-hit-budget-ms',
        DEFAULT_LOW_HIT_BUDGET_MS,
        {minimum: 1},
    );
    assert.ok(fs.statSync(keelc).isFile(), `keelc is not a file: ${keelc}`);
    assert.ok(fs.statSync(workspace).isDirectory(), `workspace is not a directory: ${workspace}`);
    assert.ok(fs.statSync(filePath).isFile(), `benchmark file is not a file: ${filePath}`);
    assert.ok(fs.statSync(definitionFile).isFile(),
        `definition file is not a file: ${definitionFile}`);
    assert.ok(lowHitQuery.length > 0, '--low-hit-query must not be empty');
    const workspaceFileCount = countWorkspaceFiles(workspace);
    if (options['expected-workspace-files'] !== undefined) {
        const expected = integerOption(options, 'expected-workspace-files', workspaceFileCount, {minimum: 1});
        assert.equal(workspaceFileCount, expected,
            'generated workspace contains an unexpected number of Keel files');
    }

    for (let index = 0; index < warmupSessions; ++index) {
        await runSession({
            keelc, workspace, filePath, definitionFile, prefix, iterations: 1, timeoutMs,
            lowHitQuery, lowHitBudgetMs,
        });
    }
    const measured = [];
    for (let index = 0; index < sessions; ++index) {
        measured.push(await runSession({
            keelc, workspace, filePath, definitionFile, prefix, iterations, timeoutMs,
            lowHitQuery, lowHitBudgetMs,
        }));
    }

    const result = {
        sessions,
        warmup_sessions: warmupSessions,
        query_iterations: iterations,
        package_prefix: prefix,
        low_hit_query: lowHitQuery,
        low_hit_budget_ms: lowHitBudgetMs,
        metrics: {
            initialize: summarize(collect(measured, 'initialize_ms')),
            workspace_symbol_low_hit: summarize(collect(measured, 'workspace_symbol_low_hit_ms')),
            workspace_symbol: summarize(collect(measured, 'workspace_symbol_ms')),
            startup: summarize(collect(measured, 'startup_ms')),
            did_open_diagnostics: summarize(collect(measured, 'did_open_ms')),
            completion: collectQuery(measured, 'completion'),
            definition: collectQuery(measured, 'definition'),
            hover: collectQuery(measured, 'hover'),
        },
        assertions: {
            initialize_capabilities: true,
            workspace_symbol_low_hit_empty: true,
            workspace_symbol_low_hit_within_budget: true,
            workspace_symbol_package_coverage: true,
            workspace_symbol_non_empty: true,
            diagnostics_empty: true,
            completion_non_empty_with_members: true,
            definition_exact_declaration: true,
            hover_non_empty: true,
            clean_shutdown: true,
        },
        workspace_file_count: workspaceFileCount,
        workspace_symbol_low_hit_count: measured[0].workspace_symbol_low_hit_count,
        workspace_symbol_count: measured[0].workspace_symbol_count,
        workspace_symbol_package_coverage: measured[0].workspace_symbol_package_coverage,
        workspace_symbol_package_coverage_count: measured[0].workspace_symbol_package_coverage.length,
    };
    process.stdout.write(`${JSON.stringify(result)}\n`);
}

main().catch((error) => {
    process.stderr.write(`${error.stack || error.message}\n`);
    process.exitCode = 1;
});
