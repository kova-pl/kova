import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import clientModule from '../editors/vscode/src/lsp_client.js';

const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'kovar-bridge-lsp-')));
const source = path.join(root, 'sample.kova');
fs.writeFileSync(source, 'package sample\npub fn bridge_answer() -> i64 { return 42 }\n');
const client = new clientModule.LspClient(path.resolve(process.argv[2]), { cwd: root });
client.on('stderr', (data) => process.stderr.write(data));
let exit;
try {
    const initialized = await client.initialize({ rootUri: pathToFileURL(root).href });
    assert.equal(initialized.serverInfo.name, 'kovar');
    assert.equal(initialized.capabilities.positionEncoding, 'utf-16');
    assert.deepEqual(initialized.capabilities.textDocumentSync, {
        openClose: true, change: 2, save: { includeText: true },
    });
    const symbols = await client.request('workspace/symbol', { query: 'bridge_answer' });
    assert.equal(symbols.length, 1);
    assert.equal(symbols[0].name, 'bridge_answer');
    assert.equal(symbols[0].location.uri, pathToFileURL(source).href);
} finally {
    exit = await client.stop();
    fs.rmSync(root, { recursive: true, force: true });
}
assert.deepEqual(exit, { code: 0, signal: null });
assert.equal(client.failure, undefined);
