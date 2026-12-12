import assert from "node:assert/strict"
import {createCipheriv, createHash} from "node:crypto"
import {readFile} from "node:fs/promises"

const key = 1024
const nonce = key + 32
const aad = nonce + 12
const input = aad + 256
const output = input + 512

function pattern(length, seed) {
  return Buffer.from(Array.from({length}, (_, i) => (seed + 29 * i + (i >>> 2)) & 255))
}

function checkAead(wasm, algorithm, symbol) {
  const memory = new Uint8Array(wasm.memory.buffer)
  const op = wasm[symbol]
  for (const length of [0, 1, 15, 16, 17, 31, 32, 63, 64, 65, 127, 128, 129, 255]) {
    for (const aadLength of [0, 1, 15, 16, 17, 65]) {
      const keyBytes = pattern(32, length)
      const nonceBytes = pattern(12, aadLength)
      const aadBytes = pattern(aadLength, length + aadLength)
      const text = pattern(length, aadLength)
      const cipher = createCipheriv(algorithm, keyBytes, nonceBytes, {authTagLength: 16})
      cipher.setAAD(aadBytes)
      const expected = Buffer.concat([cipher.update(text), cipher.final(), cipher.getAuthTag()])
      memory.set(keyBytes, key)
      memory.set(nonceBytes, nonce)
      memory.set(aadBytes, aad)
      memory.set(text, input)
      assert.equal(op(1, key, nonce, aad, aadLength, input, length, input, expected.length), 0)
      assert.deepEqual(Buffer.from(memory.subarray(input, input + expected.length)), expected)
      assert.equal(op(0, key, nonce, aad, aadLength, input, expected.length, input, length), 0)
      assert.deepEqual(Buffer.from(memory.subarray(input, input + length)), text)

      memory.set(expected, input)
      memory[input + expected.length - 1] ^= 128
      memory.fill(0xff, output, output + length)
      assert.equal(op(0, key, nonce, aad, aadLength, input, expected.length, output, length), -4)
      assert.deepEqual(Buffer.from(memory.subarray(output, output + length)), Buffer.alloc(length))
    }
  }
}

function checkHashes(wasm) {
  const memory = new Uint8Array(wasm.memory.buffer)
  for (const length of [0, 1, 111, 112, 127, 128, 129, 255, 256, 257]) {
    const text = pattern(length, 0)
    memory.set(text, input)
    for (const [algorithm, size] of [["sha384", 48], ["sha512", 64]]) {
      assert.equal(wasm.keel_rt_crypto_sha512(input, length, output, size), 0)
      assert.deepEqual(Buffer.from(memory.subarray(output, output + size)),
        createHash(algorithm).update(text).digest())
      wasm.keel_rt_crypto_zeroize(output + 1, size - 2)
      assert.deepEqual(Buffer.from(memory.subarray(output + 1, output + size - 1)), Buffer.alloc(size - 2))
    }
  }
}

for (const path of process.argv.slice(2)) {
  const module = await WebAssembly.compile(await readFile(path))
  assert.deepEqual(WebAssembly.Module.imports(module), [])
  const {exports: wasm} = await WebAssembly.instantiate(module)
  if (wasm.keel_fn_main) {
    assert.equal(wasm.keel_fn_main(), 0n, path)
    console.log(`${path}: Kova vectors passed`)
    continue
  }
  checkAead(wasm, "chacha20-poly1305", "keel_rt_crypto_chacha20_poly1305")
  checkAead(wasm, "aes-256-gcm", "keel_rt_crypto_aes256_gcm")
  checkHashes(wasm)
  console.log(`${path}: portable operators match Node crypto`)
}
