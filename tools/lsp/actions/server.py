"""LSP session state and method handlers for the Keel action engine."""

from dataclasses import dataclass
from hashlib import sha256
import re
from urllib.parse import unquote, urlsplit

from .engine import Actions, Diagnostic, KINDS, canonical_json
from .source import Document, InvalidParams, integer_param, object_param, read_range, string_param


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[-A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%]+")
_BAD_ESCAPE = re.compile(r"%(?![a-fA-F0-9]{2})")
_KIND = re.compile(r"(?:[^.\s]+(?:\.[^.\s]+)*)?")


def uri_param(value):
    value = string_param(value, "uri")
    if not _URI.fullmatch(value) or _BAD_ESCAPE.search(value):
        raise InvalidParams("uri must be an absolute, percent-encoded document URI")
    try:
        parts = urlsplit(value)
        if "[" in parts.path or "]" in parts.path:
            raise ValueError
        if parts.scheme == "file":
            if (not value.lower().startswith(("file:///", "file://localhost/"))
                    or "?" in value or "#" in value
                    or "\x00" in unquote(parts.path, errors="strict")):
                raise ValueError
    except ValueError as error:
        raise InvalidParams("invalid document URI") from error
    return value


def array_param(value, name):
    if not isinstance(value, list):
        raise InvalidParams(f"{name} must be an array")
    return value


def bool_param(value, name):
    if type(value) is not bool:
        raise InvalidParams(f"{name} must be a boolean")
    return value


def document_id(params):
    params = object_param(params, "params")
    document = object_param(params.get("textDocument"), "textDocument")
    return uri_param(document.get("uri")), document


def read_diagnostics(value, document):
    result = []
    for item in array_param(value, "diagnostics"):
        item = object_param(item, "diagnostic")
        positions = read_range(item.get("range"))
        string_param(item.get("message"), "diagnostic.message")
        if "source" in item:
            string_param(item["source"], "diagnostic.source")
        if "code" in item:
            if isinstance(item["code"], str):
                string_param(item["code"], "diagnostic.code")
            else:
                integer_param(item["code"], "diagnostic.code")
        if "severity" in item:
            integer_param(item["severity"], "diagnostic.severity", 1, 4)
        for tag in array_param(item.get("tags", []), "diagnostic.tags"):
            integer_param(tag, "diagnostic.tag", 1, 2)
        if "codeDescription" in item:
            description = object_param(item["codeDescription"], "diagnostic.codeDescription")
            uri_param(description.get("href"))
        for info in array_param(item.get("relatedInformation", []), "diagnostic.relatedInformation"):
            info = object_param(info, "diagnostic.relatedInformation entry")
            string_param(info.get("message"), "relatedInformation.message")
            location = object_param(info.get("location"), "relatedInformation.location")
            uri_param(location.get("uri"))
            read_range(location.get("range"))
        if document is not None:
            try:
                span = document.span(positions)
            except InvalidParams:
                # The diagnostic can outlive the document revision it describes.
                continue
            result.append(Diagnostic(span, item))
    return result


def validate_workspace_edit(value):
    value = object_param(value, "edit")

    def validate_edits(edits):
        for edit in array_param(edits, "edits"):
            edit = object_param(edit, "text edit")
            read_range(edit.get("range"))
            string_param(edit.get("newText"), "newText")

    if "changes" in value:
        for uri, edits in object_param(value["changes"], "changes").items():
            uri_param(uri)
            validate_edits(edits)
    if "documentChanges" in value:
        for change in array_param(value["documentChanges"], "documentChanges"):
            _, identifier = document_id(change)
            if "version" not in identifier:
                raise InvalidParams("textDocument.version is required")
            if identifier["version"] is not None:
                integer_param(identifier["version"], "textDocument.version")
            validate_edits(change.get("edits"))
    if "changes" not in value and "documentChanges" not in value:
        raise InvalidParams("edit requires changes or documentChanges")


@dataclass(frozen=True)
class OpenDocument:
    document: Document
    version: int
    revision: int


def action_key(edits):
    return sha256(canonical_json(edits).encode("ascii")).hexdigest()


class Session:
    def __init__(self):
        self.documents = {}
        self.revision = 0
        self.initialized = False
        self.shutdown = False
        self.exit = False
        self.versioned_edits = False
        self.deferred_edits = False

    def dispatch(self, message):
        if not isinstance(message, dict):
            return self.error(None, -32600, "Invalid Request")
        request = "id" in message
        request_id = message.get("id")
        method = message.get("method")
        if (message.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method
                or (request_id is not None and type(request_id) not in (int, str))):
            return self.error(None, -32600, "Invalid Request")

        params = message.get("params")
        try:
            if request:
                result = self.request(method, params)
                return {"jsonrpc": "2.0", "id": request_id, "result": result}
            self.notify(method, params)
        except InvalidParams as error:
            if request:
                return self.error(request_id, -32602, str(error))
        except RpcError as error:
            if request:
                return self.error(request_id, error.code, str(error))
        return None

    @staticmethod
    def error(request_id, code, message):
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    def request(self, method, params):
        if self.shutdown:
            raise RpcError(-32600, "Server shut down")
        if method == "initialize" and not self.initialized:
            return self.initialize(params)
        if not self.initialized:
            raise RpcError(-32002, "Server not initialized")
        if method == "initialize":
            raise RpcError(-32600, "Server already initialized")
        if method == "shutdown":
            if params is not None and params != {}:
                raise InvalidParams("shutdown takes no parameters")
            self.shutdown = True
            return None
        if method == "textDocument/codeAction":
            return self.code_actions(params)
        if method == "codeAction/resolve":
            return self.resolve(params)
        raise RpcError(-32601, "Method not found")

    def notify(self, method, params):
        if method == "exit":
            self.exit = True
        if not self.initialized or self.shutdown:
            return
        if method in ("textDocument/didOpen", "textDocument/didChange", "textDocument/didClose"):
            uri, identifier = document_id(params)
            if method == "textDocument/didClose":
                self.documents.pop(uri, None)
                return

            version = integer_param(identifier.get("version"), "textDocument.version")
            opened = self.documents.get(uri)
            if method == "textDocument/didOpen":
                if opened is not None:
                    return
                if "languageId" in identifier:
                    string_param(identifier["languageId"], "textDocument.languageId")
                document = Document(identifier.get("text"))
            else:
                if opened is None or version <= opened.version:
                    return
                document = self.change(opened.document, params.get("contentChanges"))
            self.revision += 1
            self.documents[uri] = OpenDocument(document, version, self.revision)

    @staticmethod
    def change(document, changes):
        for entry in array_param(changes, "contentChanges"):
            change = object_param(entry, "contentChanges entry")
            text = string_param(change.get("text"), "change.text")
            if "range" in change:
                span = document.span(read_range(change["range"]))
                if "rangeLength" in change:
                    length = integer_param(change["rangeLength"], "rangeLength", 0)
                    if length != document.utf16_units(span.start, span.end):
                        raise InvalidParams("rangeLength does not match the UTF-16 range")
                text = document.text[:span.start] + text + document.text[span.end:]
            elif "rangeLength" in change:
                raise InvalidParams("rangeLength requires a range")
            document = Document(text)
        return document

    def initialize(self, params):
        params = object_param(params, "params")
        if params.get("processId") is not None:
            integer_param(params["processId"], "processId", 0)
        if params.get("rootUri") is not None:
            uri_param(params["rootUri"])
        capabilities = object_param(params.get("capabilities", {}), "capabilities")
        workspace = object_param(capabilities.get("workspace", {}), "capabilities.workspace")
        edits = object_param(workspace.get("workspaceEdit", {}), "workspaceEdit")
        versioned_edits = bool_param(edits.get("documentChanges", False), "documentChanges")
        text = object_param(capabilities.get("textDocument", {}), "capabilities.textDocument")
        actions = object_param(text.get("codeAction", {}), "codeAction")
        data_support = bool_param(actions.get("dataSupport", False), "dataSupport")
        resolve = object_param(actions.get("resolveSupport", {}), "resolveSupport")
        properties = array_param(resolve.get("properties", []), "resolveSupport.properties")
        for prop in properties:
            string_param(prop, "resolveSupport.properties entry")

        self.versioned_edits = versioned_edits
        self.deferred_edits = data_support and "edit" in properties
        self.initialized = True
        return {
            "capabilities": {
                "positionEncoding": "utf-16",
                "textDocumentSync": {"openClose": True, "change": 2},
                "codeActionProvider": {"codeActionKinds": list(KINDS), "resolveProvider": True},
            },
            "serverInfo": {"name": "keel-code-actions"},
        }

    def workspace_edit(self, uri, opened, edits):
        if self.versioned_edits:
            return {"documentChanges": [{"textDocument": {"uri": uri, "version": opened.version},
                                         "edits": edits}]}
        return {"changes": {uri: edits}}

    def code_actions(self, params):
        uri, _ = document_id(params)
        positions = read_range(params.get("range"))
        context = object_param(params.get("context"), "context")
        trigger = integer_param(context.get("triggerKind", 1), "triggerKind", 1, 2)
        only = context.get("only")
        if "only" in context:
            for kind in array_param(only, "only"):
                if not _KIND.fullmatch(string_param(kind, "only entry")):
                    raise InvalidParams("only entries must be dot-separated code action kinds")

        opened = self.documents.get(uri)
        diagnostics = read_diagnostics(context.get("diagnostics"), opened.document if opened else None)
        if opened is None:
            return []
        selection = opened.document.span(positions)
        actions = Actions(opened.document).code_actions(selection, diagnostics, only, trigger)
        result = []
        for action in actions:
            value = {"title": action.title, "kind": action.kind}
            if action.diagnostics:
                value["diagnostics"] = [diagnostic.payload for diagnostic in action.diagnostics]
            if action.preferred:
                value["isPreferred"] = True

            edits = [edit.to_lsp(opened.document) for edit in action.edits]
            if self.deferred_edits:
                value["data"] = {"uri": uri, "revision": opened.revision,
                                 "range": opened.document.lsp_range(selection), "key": action_key(edits)}
            else:
                value["edit"] = self.workspace_edit(uri, opened, edits)
            result.append(value)
        return result

    def resolve(self, params):
        action = object_param(params, "params")
        title = string_param(action.get("title"), "title")
        kind = string_param(action.get("kind"), "kind")
        if not title or kind not in KINDS:
            raise InvalidParams("expected a Keel code action")
        if "isPreferred" in action:
            bool_param(action["isPreferred"], "isPreferred")
        if "data" not in action and "edit" in action:
            read_diagnostics(action.get("diagnostics", []), None)
            validate_workspace_edit(action["edit"])
            return action

        data = object_param(action.get("data"), "data")
        uri = uri_param(data.get("uri"))
        revision = integer_param(data.get("revision"), "data.revision", 1)
        positions = read_range(data.get("range"))
        key = string_param(data.get("key"), "data.key")
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise InvalidParams("invalid action key")

        opened = self.documents.get(uri)
        if opened is None or opened.revision != revision:
            raise RpcError(-32801, "Document changed since this code action was computed")
        selection = opened.document.span(positions)
        diagnostics = read_diagnostics(action.get("diagnostics", []), opened.document)
        for candidate in Actions(opened.document).code_actions(selection, diagnostics, (kind,)):
            edits = [edit.to_lsp(opened.document) for edit in candidate.edits]
            if candidate.title == title and action_key(edits) == key:
                edit = self.workspace_edit(uri, opened, edits)
                if "edit" in action and action["edit"] != edit:
                    raise InvalidParams("edit does not match the Keel code action")
                return {**action, "edit": edit}
        raise InvalidParams("code action does not match the document and selection")
