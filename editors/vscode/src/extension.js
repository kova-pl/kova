'use strict';

const path = require('node:path');
const vscode = require('vscode');
const { LspClient } = require('./lsp_client');

let client;

const selector = { language: 'kovar', scheme: 'file' };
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

function diagnostic(item) {
    const result = new vscode.Diagnostic(range(item.range), item.message,
        item.severity ? item.severity - 1 : vscode.DiagnosticSeverity.Error);
    result.code = item.code;
    result.source = item.source ?? 'kovar';
    return result;
}

function location(item) {
    if (item.targetUri) {
        return {
            targetUri: vscode.Uri.parse(item.targetUri),
            targetRange: range(item.targetRange),
            targetSelectionRange: range(item.targetSelectionRange),
            originSelectionRange: item.originSelectionRange && range(item.originSelectionRange)
        };
    }
    if (item.location) return new vscode.Location(vscode.Uri.parse(item.location.uri), range(item.location.range));
    return new vscode.Location(vscode.Uri.parse(item.uri), range(item.range));
}

function symbolInformation(item) {
    return new vscode.SymbolInformation(item.name, item.kind - 1, item.containerName ?? '',
        location(item));
}

function workspaceEdit(edit) {
    const result = new vscode.WorkspaceEdit();
    for (const [uri, edits] of Object.entries(edit?.changes ?? {})) {
        result.set(vscode.Uri.parse(uri),
            edits.map((item) => vscode.TextEdit.replace(range(item.range), item.newText)));
    }
    for (const change of edit?.documentChanges ?? []) {
        const target = change.textDocument?.uri;
        if (!target) continue;
        result.set(vscode.Uri.parse(target),
            (change.edits ?? []).map((item) => vscode.TextEdit.replace(range(item.range), item.newText)));
    }
    return result;
}

function codeAction(item) {
    const kind = item.kind ? vscode.CodeActionKind.Empty.append(item.kind) : undefined;
    const action = new vscode.CodeAction(item.title, kind ?? vscode.CodeActionKind.QuickFix);
    action.edit = workspaceEdit(item.edit);
    action.diagnostics = (item.diagnostics ?? []).map(diagnostic);
    action.isPreferred = item.isPreferred === true;
    return action;
}

function signatureHelp(item) {
    const help = new vscode.SignatureHelp();
    help.signatures = (item.signatures ?? []).map((signature) => {
        const result = new vscode.SignatureInformation(signature.label,
            signature.documentation && markup(signature.documentation));
        result.parameters = (signature.parameters ?? []).map((parameter) =>
            new vscode.ParameterInformation(parameter.label,
                parameter.documentation && markup(parameter.documentation)));
        return result;
    });
    help.activeSignature = item.activeSignature ?? 0;
    help.activeParameter = item.activeParameter ?? 0;
    return help;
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
            location(symbol.location));
    }
    const result = new vscode.DocumentSymbol(symbol.name, symbol.detail ?? '', symbol.kind - 1,
        range(symbol.range), range(symbol.selectionRange));
    result.children = (symbol.children ?? []).map(documentSymbol);
    return result;
}

function inlayHint(item) {
    const result = new vscode.InlayHint(position(item.position), item.label);
    if (item.kind) result.kind = item.kind;
    if (item.tooltip) result.tooltip = typeof item.tooltip === 'string' ? item.tooltip : markup(item.tooltip);
    if (item.paddingLeft !== undefined) result.paddingLeft = item.paddingLeft;
    if (item.paddingRight !== undefined) result.paddingRight = item.paddingRight;
    if (item.textEdits?.length) {
        result.textEdits = item.textEdits.map((edit) => vscode.TextEdit.replace(range(edit.range), edit.newText));
    }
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
                return Array.isArray(locations) ? locations.map(location) : location(locations);
            }
        }));
    }
    if (capabilities.referencesProvider) {
        context.subscriptions.push(vscode.languages.registerReferenceProvider(selector, {
            async provideReferences(document, point, referenceContext, token) {
                const locations = await request('textDocument/references', {
                    ...pointParams(document, point),
                    context: { includeDeclaration: referenceContext.includeDeclaration }
                }, token);
                return locations?.map(location);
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
    if (capabilities.signatureHelpProvider) {
        context.subscriptions.push(vscode.languages.registerSignatureHelpProvider(selector, {
            async provideSignatureHelp(document, point, token) {
                const result = await request('textDocument/signatureHelp', pointParams(document, point), token);
                return result && signatureHelp(result);
            }
        }, ...(capabilities.signatureHelpProvider.triggerCharacters ?? [])));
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
    if (capabilities.workspaceSymbolProvider) {
        context.subscriptions.push(vscode.languages.registerWorkspaceSymbolProvider({
            async provideWorkspaceSymbols(query, token) {
                const symbols = await request('workspace/symbol', { query }, token);
                return symbols?.map(symbolInformation);
            }
        }));
    }
    if (capabilities.renameProvider) {
        context.subscriptions.push(vscode.languages.registerRenameProvider(selector, {
            async prepareRename(document, point, token) {
                const result = await request('textDocument/prepareRename',
                    pointParams(document, point), token);
                if (!result) return undefined;
                return { range: range(result.range), placeholder: result.placeholder };
            },
            async provideRenameEdits(document, point, newName, token) {
                const edit = await request('textDocument/rename', {
                    ...pointParams(document, point), newName
                }, token);
                return edit && workspaceEdit(edit);
            }
        }));
    }
    if (capabilities.codeActionProvider) {
        context.subscriptions.push(vscode.languages.registerCodeActionsProvider(selector, {
            async provideCodeActions(document, docRange, actionContext, token) {
                const actions = await request('textDocument/codeAction', {
                    textDocument: documentId(document),
                    range: {
                        start: { line: docRange.start.line, character: docRange.start.character },
                        end: { line: docRange.end.line, character: docRange.end.character }
                    },
                    context: {
                        diagnostics: [],
                        only: actionContext.only ? [actionContext.only.value] : undefined
                    }
                }, token);
                return actions?.map(codeAction);
            }
        }, { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] }));
    }
    const legend = capabilities.semanticTokensProvider?.legend;
    if (capabilities.semanticTokensProvider && Array.isArray(legend?.tokenTypes)) {
        const emitter = new vscode.EventEmitter();
        const provider = {
            onDidChangeSemanticTokens: emitter.event,
            async provideDocumentSemanticTokens(document, token) {
                const result = await request('textDocument/semanticTokens/full', {
                    textDocument: documentId(document)
                }, token);
                return result && new vscode.SemanticTokens(new Uint32Array(result.data));
            },
            releaseDocumentSemanticTokens() {}
        };
        context.subscriptions.push(emitter, vscode.languages.registerDocumentSemanticTokensProvider(
            selector, provider, new vscode.SemanticTokensLegend(legend.tokenTypes, legend.tokenModifiers ?? [])));
    }
    if (capabilities.inlayHintProvider) {
        context.subscriptions.push(vscode.languages.registerInlayHintsProvider(selector, {
            async provideInlayHints(document, docRange, token) {
                const hints = await request('textDocument/inlayHint', {
                    textDocument: documentId(document),
                    range: {
                        start: { line: docRange.start.line, character: docRange.start.character },
                        end: { line: docRange.end.line, character: docRange.end.character }
                    }
                }, token);
                return hints?.map(inlayHint);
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
    collection.set(uri, message.diagnostics.map(diagnostic));
}

async function start(context) {
    if (client) return;
    const folder = vscode.workspace.workspaceFolders?.[0]?.uri;
    const cwd = folder?.scheme === 'file' ? folder.fsPath : undefined;
    const configured = vscode.workspace.getConfiguration('kovar', folder).get('kovarPath', 'kovar');
    if (typeof configured !== 'string' || configured.trim().length === 0) {
        void vscode.window.showErrorMessage('Kovar: kovar.kovarPath must name a kovar executable.');
        return;
    }
    const setting = configured.trim();
    const executable = setting.includes('/') || setting.includes('\\')
        ? path.resolve(cwd ?? process.cwd(), setting) : setting;
    const output = vscode.window.createOutputChannel('Kovar');
    const diagnostics = vscode.languages.createDiagnosticCollection('kovar');
    context.subscriptions.push(output, diagnostics);

    const connection = new LspClient(executable, { cwd });
    client = connection;
    let ready = false;
    connection.on('stderr', (message) => output.append(message));
    connection.on('failure', (error) => {
        diagnostics.clear();
        output.appendLine(`Kovar language server stopped: ${error.message}`);
        if (client === connection) client = undefined;
        if (ready && !connection.stopping) {
            void vscode.window.showWarningMessage(
                'Kovar language server stopped unexpectedly.', 'Show Output'
            ).then((choice) => { if (choice) output.show(); });
        }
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
                workspace: { symbol: {} },
                textDocument: {
                    synchronization: { didSave: true },
                    hover: { contentFormat: ['markdown', 'plaintext'] },
                    definition: { linkSupport: true },
                    references: {},
                    completion: { completionItem: { snippetSupport: true, insertReplaceSupport: true } },
                    signatureHelp: {
                        signatureInformation: {
                            documentationFormat: ['markdown', 'plaintext'],
                            parameterInformation: { labelOffsetSupport: true }
                        }
                    },
                    documentSymbol: { hierarchicalDocumentSymbolSupport: true },
                    rename: { prepareSupport: true },
                    codeAction: {
                        codeActionLiteralSupport: {
                            codeActionKind: { valueSet: ['quickfix'] }
                        }
                    },
                    semanticTokens: {
                        requests: { full: true },
                        tokenTypes: [],
                        tokenModifiers: [],
                        formats: ['relative'],
                        overlappingTokenSupport: false,
                        multilineTokenSupport: false
                    },
                    inlayHint: { dynamicRegistration: false },
                    formatting: {},
                    publishDiagnostics: { versionSupport: true }
                }
            }
        });
    } catch (error) {
        if (client === connection) client = undefined;
        output.appendLine(`Could not initialize ${executable}: ${error.message}`);
        void connection.stop();
        void vscode.window.showWarningMessage('Kovar could not start its language server.', 'Show Output')
            .then((choice) => { if (choice) output.show(); });
        return;
    }

    ready = true;
    const capabilities = result.capabilities ?? {};
    registerProviders(context, connection, capabilities, output);
    const sync = capabilities.textDocumentSync;
    const changeKind = typeof sync === 'number' ? sync : sync?.change;
    const openClose = typeof sync === 'number' ? sync !== 0 : sync?.openClose;
    const save = typeof sync === 'number' ? false : sync?.save;
    const saveOptions = save !== null && typeof save === 'object' ? save : undefined;
    const saveEnabled = save === true || saveOptions !== undefined;
    const includeSaveText = saveOptions?.includeText === true;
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
        vscode.workspace.onDidSaveTextDocument((document) => {
            if (!saveEnabled || !vscode.languages.match(selector, document)) return;
            const params = { textDocument: documentId(document) };
            if (includeSaveText) params.text = document.getText();
            connection.notify('textDocument/didSave', params);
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
