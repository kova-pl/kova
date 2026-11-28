'use strict';

const { spawn } = require('node:child_process');
const { EventEmitter } = require('node:events');

const headerLimit = 8192;
const bodyLimit = 64 * 1024 * 1024;

class LspClient extends EventEmitter {
    constructor(executable, { cwd, timeout = 15000 } = {}) {
        super();
        this.timeout = timeout;
        this.nextId = 1;
        this.pending = new Map();
        this.buffer = Buffer.alloc(0);
        this.contentLength = undefined;
        this.stopping = false;
        this.child = spawn(executable, ['lsp'], { cwd, stdio: 'pipe', windowsHide: true });
        this.exited = new Promise((resolve) => {
            this.child.once('close', (code, signal) => {
                this.status = { code, signal };
                if (!this.stopping || this.pending.size) {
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
        this.child.stderr.on('data', (data) => this.emit('stderr', data));
        this.child.stderr.on('error', (error) => this.fail(error));
    }

    async initialize(params = {}) {
        const initialized = await this.request('initialize', {
            processId: process.pid,
            rootUri: null,
            capabilities: { general: { positionEncodings: ['utf-16'] } },
            ...params
        });
        this.notify('initialized', {});
        return initialized;
    }

    request(method, params, timeout = this.timeout) {
        if (this.failure || this.status) {
            return Promise.reject(this.failure ?? new Error('keelc lsp has stopped'));
        }
        const id = this.nextId++;
        return new Promise((resolve, reject) => {
            const timer = setTimeout(() => {
                this.pending.delete(id);
                reject(new Error(`LSP request timed out: ${method}`));
            }, timeout);
            this.pending.set(id, { resolve, reject, timer });
            try {
                this.send({ id, method, params });
            } catch (error) {
                this.fail(error);
            }
        });
    }

    notify(method, params) {
        if (this.failure || this.status) return;
        try {
            this.send({ method, params });
        } catch (error) {
            this.fail(error);
        }
    }

    send(message) {
        const body = Buffer.from(JSON.stringify({ jsonrpc: '2.0', ...message }), 'utf8');
        if (body.length > bodyLimit) throw new Error('LSP message exceeds the size limit');
        this.child.stdin.write(Buffer.concat([
            Buffer.from(`Content-Length: ${body.length}\r\n\r\n`, 'ascii'),
            body
        ]));
    }

    read(chunk) {
        if (this.failure) return;
        this.buffer = this.buffer.length ? Buffer.concat([this.buffer, chunk]) : chunk;
        try {
            for (;;) {
                if (this.contentLength === undefined) {
                    const boundary = this.buffer.indexOf('\r\n\r\n');
                    if (boundary === -1 && this.buffer.length <= headerLimit) return;
                    if (boundary === -1 || boundary + 4 > headerLimit) {
                        throw new Error('Oversized LSP message header');
                    }
                    const header = this.buffer.toString('ascii', 0, boundary);
                    const lengths = Array.from(header.matchAll(/^content-length:[ \t]*(\d+)[ \t]*$/gim));
                    const size = Number(lengths[0]?.[1]);
                    if (lengths.length !== 1 || !Number.isSafeInteger(size) || size <= 0 || size > bodyLimit) {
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
                this.send({ id: message.id, error: { code: -32601, message: 'Method not found' } });
            } else {
                this.emit('notification', message.method, message.params);
            }
            return;
        }
        const request = this.pending.get(message.id);
        if (!request) return;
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
        for (const { reject, timer } of this.pending.values()) {
            clearTimeout(timer);
            reject(error);
        }
        this.pending.clear();
        if (!this.status) this.child.kill();
        this.emit('failure', error);
    }

    stop() {
        if (!this.stopping) this.stopping = this.stopGracefully();
        return this.stopping;
    }

    async stopGracefully() {
        this.stopping = true;
        if (this.status || this.failure) return this.exited;
        let timer;
        try {
            await this.request('shutdown', undefined, 3000);
            this.notify('exit');
            this.child.stdin.end();
            return await Promise.race([
                this.exited,
                new Promise((_, reject) => {
                    timer = setTimeout(() => reject(new Error('LSP exit timed out')), 3000);
                })
            ]);
        } catch (error) {
            this.fail(error);
            return this.exited;
        } finally {
            clearTimeout(timer);
        }
    }
}

module.exports = { LspClient };
