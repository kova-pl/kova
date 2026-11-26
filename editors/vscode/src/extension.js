'use strict';

const path = require('node:path');
const vscode = require('vscode');
const { LspClient } = require('./lsp_client');

let client;

const selector = { language: 'keel', scheme: 'file' };
const position = (point) => new vscode.Position(point.line, point.character);
const range = (span) => new vscode.Range(position(span.start), position(span.end));
const documentId = (document) => ({ uri: document.uri.toString() });
const pointParams = (document, point) => ({
    textDocument: documentId(document),
    position: { line: point.line, character: point.character }
});

function markup(content) {
    if (typeof content === 'string') return new vscode.MarkdownString(content);
    const markdown = new vscode.MarkdownString();
    if (content.language) return markdown.appendCodeblock(content.value, content.language);
    return content.kind === 'plaintext' ? markdown.appendText(content.value) : markdown.appendMarkdown(content.value);
}

function definition(location) {
    if (location.targetUri) {
        return {
            targetUri: vscode.Uri.parse(location.targetUri),
            targetRange: range(location.targetRange),
            targetSelectionRange: range(location.targetSelectionRange),
            originSelectionRange: location.originSelectionRange && range(location.originSelectionRange)
        };
    }
    return new vscode.Location(vscode.Uri.parse(location.uri), range(location.range));
}

function completion(item) {
    const result = new vscode.CompletionItem(item.label, item.kind ? item.kind - 1 : undefined);
    result.detail = item.detail;
    result.documentation = item.documentation && markup(item.documentation);
    result.sortText = item.sortText;
    result.filterText = item.filterText;
    const text = item.textEdit?.newText ?? item.insertText;
    if (text !== undefined) {
        result.insertText = item.insertTextFormat === 2 ? new vscode.SnippetString(text) : text;
    }
    if (item.textEdit?.range) result.range = range(item.textEdit.range);
    if (item.textEdit?.insert && item.textEdit?.replace) {
        result.range = { inserting: range(item.textEdit.insert), replacing: range(item.textEdit.replace) };
    }
    result.additionalTextEdits = item.additionalTextEdits?.map((edit) =>
        vscode.TextEdit.replace(range(edit.range), edit.newText));
    result.commitCharacters = item.commitCharacters;
    return result;
}

function documentSymbol(symbol) {
    if (symbol.location) {
        return new vscode.SymbolInformation(symbol.name, symbol.kind - 1, symbol.containerName ?? '',
            definition(symbol.location));
    }
    const result = new vscode.DocumentSymbol(symbol.name, symbol.detail ?? '', symbol.kind - 1,
        range(symbol.range), range(symbol.selectionRange));
    result.children = (symbol.children ?? []).map(documentSymbol);
    return result;
}

function registerProviders(context, connection, capabilities, output) {
    const request = async (method, params, token) => {
        if (token.isCancellationRequested || connection.failure) return undefined;
        try {
            const result = await connection.request(method, params);
            return token.isCancellationRequested ? undefined : result;
        } catch (error) {
            if (!connection.failure && !token.isCancellationRequested) {
                output.appendLine(`${method}: ${error.message}`);
            }
            return undefined;
        }
    };
    if (capabilities.hoverProvider) {
        context.subscriptions.push(vscode.languages.registerHoverProvider(selector, {
            async provideHover(document, point, token) {
                const hover = await request('textDocument/hover', pointParams(document, point), token);
                if (!hover) return undefined;
                const contents = Array.isArray(hover.contents) ? hover.contents : [hover.contents];
                return new vscode.Hover(contents.map(markup), hover.range && range(hover.range));
            }
        }));
    }
    if (capabilities.definitionProvider) {
        context.subscriptions.push(vscode.languages.registerDefinitionProvider(selector, {
            async provideDefinition(document, point, token) {
                const locations = await request('textDocument/definition', pointParams(document, point), token);
                if (!locations) return undefined;
                return Array.isArray(locations) ? locations.map(definition) : definition(locations);
            }
        }));
    }
    if (capabilities.completionProvider) {
        context.subscriptions.push(vscode.languages.registerCompletionItemProvider(selector, {
            async provideCompletionItems(document, point, token, trigger) {
                const response = await request('textDocument/completion', {
                    ...pointParams(document, point),
                    context: { triggerKind: trigger.triggerKind + 1, triggerCharacter: trigger.triggerCharacter }
                }, token);
                if (!response) return undefined;
                return Array.isArray(response) ? response.map(completion) :
                    new vscode.CompletionList(response.items.map(completion), response.isIncomplete);
            }
        }, ...(capabilities.completionProvider.triggerCharacters ?? [])));
    }
    if (capabilities.documentSymbolProvider) {
        context.subscriptions.push(vscode.languages.registerDocumentSymbolProvider(selector, {
            async provideDocumentSymbols(document, token) {
                const symbols = await request('textDocument/documentSymbol', {
                    textDocument: documentId(document)
                }, token);
                return symbols?.map(documentSymbol);
            }
        }));
    }
    if (capabilities.documentFormattingProvider) {
        context.subscriptions.push(vscode.languages.registerDocumentFormattingEditProvider(selector, {
            async provideDocumentFormattingEdits(document, options, token) {
                const edits = await request('textDocument/formatting', {
                    textDocument: documentId(document), options
                }, token);
                return edits?.map((edit) => vscode.TextEdit.replace(range(edit.range), edit.newText));
            }
        }));
    }
}

function showDiagnostics(collection, message) {
    const uri = vscode.Uri.parse(message.uri);
    const current = vscode.workspace.textDocuments.find((document) => document.uri.toString() === message.uri);
    if (!current || (message.version !== undefined && message.version !== current.version)) return;
    collection.set(uri, message.diagnostics.map((item) => {
        const result = new vscode.Diagnostic(range(item.range), item.message,
            item.severity ? item.severity - 1 : vscode.DiagnosticSeverity.Error);
        result.code = item.code;
        result.source = item.source ?? 'keelc';
        return result;
    }));
}

async function start(context) {
    if (client) return;
    const folder = vscode.workspace.workspaceFolders?.[0]?.uri;
    const cwd = folder?.scheme === 'file' ? folder.fsPath : undefined;
    const configured = vscode.workspace.getConfiguration('keel', folder).get('keelcPath', 'keelc');
    const executable = configured.includes('/') || configured.includes('\\')
        ? path.resolve(cwd ?? process.cwd(), configured) : configured;
    const output = vscode.window.createOutputChannel('Keel');
    const diagnostics = vscode.languages.createDiagnosticCollection('keel');
    context.subscriptions.push(output, diagnostics);

    const connection = new LspClient(executable, { cwd });
    client = connection;
    connection.on('stderr', (message) => output.append(message));
    connection.on('failure', (error) => {
        diagnostics.clear();
        output.appendLine(error.message);
    });
    connection.on('notification', (method, params) => {
        if (method === 'textDocument/publishDiagnostics') showDiagnostics(diagnostics, params);
    });

    let result;
    try {
        result = await connection.initialize({
            rootUri: folder?.toString() ?? null,
            workspaceFolders: vscode.workspace.workspaceFolders?.map((item) => ({
                name: item.name, uri: item.uri.toString()
            })) ?? null,
            capabilities: {
                general: { positionEncodings: ['utf-16'] },
                textDocument: {
                    hover: { contentFormat: ['markdown', 'plaintext'] },
                    definition: { linkSupport: true },
                    completion: { completionItem: { snippetSupport: true, insertReplaceSupport: true } },
                    documentSymbol: { hierarchicalDocumentSymbolSupport: true },
                    publishDiagnostics: { versionSupport: true }
                }
            }
        });
    } catch (error) {
        output.appendLine(`Could not initialize ${executable}: ${error.message}`);
        void connection.stop();
        void vscode.window.showWarningMessage('Keel could not start its language server.', 'Show Output')
            .then((choice) => { if (choice) output.show(); });
        return;
    }

    const capabilities = result.capabilities ?? {};
    registerProviders(context, connection, capabilities, output);
    const sync = capabilities.textDocumentSync;
    const changeKind = typeof sync === 'number' ? sync : sync?.change;
    const openClose = typeof sync === 'number' ? sync !== 0 : sync?.openClose;
    const open = (document) => {
        if (!openClose || !vscode.languages.match(selector, document)) return;
        connection.notify('textDocument/didOpen', {
            textDocument: {
                ...documentId(document), languageId: document.languageId,
                version: document.version, text: document.getText()
            }
        });
    };
    context.subscriptions.push(
        vscode.workspace.onDidOpenTextDocument(open),
        vscode.workspace.onDidChangeTextDocument(({ document, contentChanges }) => {
            if (!changeKind || !contentChanges.length || !vscode.languages.match(selector, document)) return;
            const changes = changeKind === 1 ? [{ text: document.getText() }] :
                contentChanges.map((edit) => ({
                    range: {
                        start: { line: edit.range.start.line, character: edit.range.start.character },
                        end: { line: edit.range.end.line, character: edit.range.end.character }
                    },
                    rangeLength: edit.rangeLength,
                    text: edit.text
                }));
            connection.notify('textDocument/didChange', {
                textDocument: { ...documentId(document), version: document.version },
                contentChanges: changes
            });
        }),
        vscode.workspace.onDidCloseTextDocument((document) => {
            if (!vscode.languages.match(selector, document)) return;
            diagnostics.delete(document.uri);
            if (openClose) connection.notify('textDocument/didClose', { textDocument: documentId(document) });
        })
    );
    vscode.workspace.textDocuments.forEach(open);
}

async function activate(context) {
    if (vscode.workspace.isTrusted) await start(context);
    else context.subscriptions.push(vscode.workspace.onDidGrantWorkspaceTrust(() => start(context)));
}

function deactivate() {
    return client?.stop();
}

module.exports = { activate, deactivate };
