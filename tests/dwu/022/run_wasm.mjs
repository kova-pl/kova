import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

const module = await WebAssembly.compile(readFileSync(process.argv[2]));
assert.deepEqual(WebAssembly.Module.imports(module), []);
const instance = await WebAssembly.instantiate(module, {});
assert.equal(instance.exports.keel_fn_main(), 21n);
