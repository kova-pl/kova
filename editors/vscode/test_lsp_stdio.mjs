import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import clientModule from './src/lsp_client.js';

const compiler = path.resolve(process.argv[2] ?? 'build/wave-eco-release/keelc');
const { LspClient } = clientModule;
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
        const timer = setTimeout(() => failed(new Error('Diagnostics notification timed out')), 5000);
        client.on('notification', notification);
        client.on('failure', failed);
    });
}

const uri = pathToFileURL(path.join(path.dirname(compiler), 'lsp – smoke.keel')).href;
const text = 'package smoke\n// UTF-8 framing 😀\npub fn answer() -> i64 { 42 }\n';

let exit;
try {
    const initialized = await client.initialize();
    assert.equal(initialized.serverInfo.name, 'keelc');
    assert.equal(initialized.capabilities.positionEncoding, 'utf-16');
    assert.equal(initialized.capabilities.hoverProvider, true);

    const opened = diagnosticsFor(uri, 1);
    client.notify('textDocument/didOpen', {
        textDocument: { uri, languageId: 'keel', version: 1, text }
    });
    assert.deepEqual(await opened, []);

    const hover = await client.request('textDocument/hover', {
        textDocument: { uri },
        position: { line: 2, character: 9 }
    });
    assert.match(hover.contents.value, /fn answer\(\).*i64/);

    const broken = diagnosticsFor(uri, 2);
    client.notify('textDocument/didChange', {
        textDocument: { uri, version: 2 },
        contentChanges: [{ text: 'package smoke\npub fn answer( {\n' }]
    });
    const errors = await broken;
    assert.ok(errors.some((item) => item.severity === 1 && /^E01/.test(item.code)), JSON.stringify(errors));

    const repaired = diagnosticsFor(uri, 3);
    client.notify('textDocument/didChange', {
        textDocument: { uri, version: 3 },
        contentChanges: [{ text }]
    });
    assert.deepEqual(await repaired, []);

    const closed = diagnosticsFor(uri, 3);
    client.notify('textDocument/didClose', { textDocument: { uri } });
    assert.deepEqual(await closed, []);
} finally {
    exit = await client.stop();
}

assert.deepEqual(exit, { code: 0, signal: null });
assert.equal(client.failure, undefined);
console.log('Keel LSP stdio test passed');
