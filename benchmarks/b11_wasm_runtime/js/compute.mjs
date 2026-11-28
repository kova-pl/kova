const MASK32 = 0xffffffff
const SHA_K = Uint32Array.from([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
])

const add32 = (a, b) => (a + b) >>> 0
const rotr = (x, n) => ((x >>> n) | (x << (32 - n))) >>> 0

function sha256(input) {
  const iv = Uint32Array.from([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ])
  const w = Uint32Array.from([
    input[0], input[1], input[2], input[3], input[4], input[5], input[6], input[7],
    0x80000000, 0, 0, 0, 0, 0, 0, 256,
  ])
  let a = iv[0], b = iv[1], c = iv[2], d = iv[3]
  let e = iv[4], f = iv[5], g = iv[6], h = iv[7]
  for (let i = 0; i < 64; i++) {
    const slot = i % 16
    if (i >= 16) {
      const x = w[(slot + 1) % 16]
      const y = w[(slot + 14) % 16]
      const s0 = rotr(x, 7) ^ rotr(x, 18) ^ (x >>> 3)
      const s1 = rotr(y, 17) ^ rotr(y, 19) ^ (y >>> 10)
      w[slot] = add32(add32(add32(w[slot], s0), w[(slot + 9) % 16]), s1)
    }
    const s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)
    const choose = (e & f) ^ (~e & g)
    const t1 = add32(add32(add32(add32(h, s1), choose), SHA_K[i]), w[slot])
    const s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)
    const majority = (a & b) ^ (a & c) ^ (b & c)
    const t2 = add32(s0, majority)
    h = g
    g = f
    f = e
    e = add32(d, t1)
    d = c
    c = b
    b = a
    a = add32(t1, t2)
  }
  return Uint32Array.from([
    add32(iv[0], a), add32(iv[1], b), add32(iv[2], c), add32(iv[3], d),
    add32(iv[4], e), add32(iv[5], f), add32(iv[6], g), add32(iv[7], h),
  ])
}

const NESTED = {
  symbols: [97, 0, 0, 98, -1, -1],
  first: [1, 0, 0, 4, 0, 0],
  second: [0, 2, 3, 0, 0, 0],
  accept: 4,
}
const ALTERNATIVE = {
  symbols: [0, 97, 98, 97, 99, -1],
  first: [1, 2, 4, 4, 5, 0],
  second: [3, 0, 0, 0, 0, 0],
  accept: 5,
}

function closure(nfa, seed) {
  let states = seed
  let previous = 0
  while (previous !== states) {
    previous = states
    for (let s = 0; s < 6; s++) {
      if ((previous & (1 << s)) !== 0 && nfa.symbols[s] === 0) {
        states |= (1 << nfa.first[s]) | (1 << nfa.second[s])
      }
    }
  }
  return states
}

function regexMatch(nfa, sample, alternate) {
  const length = alternate ? 2 + Number(sample % 2n) : 128 + Number(sample % 64n)
  let states = closure(nfa, 1)
  for (let pos = 0; pos < length; pos++) {
    let ch
    if (pos === length - 1) {
      ch = sample % 5n === 0n ? 120 : alternate ? 99 : 98
    } else if (alternate && pos === 1) {
      ch = 98
    } else {
      ch = 97
    }
    let next = 0
    for (let s = 0; s < 6; s++) {
      if ((states & (1 << s)) !== 0 && nfa.symbols[s] === ch) {
        next |= 1 << nfa.first[s]
      }
    }
    states = closure(nfa, next)
  }
  return (states & (1 << nfa.accept)) !== 0
}

const MASK64 = (1n << 64n) - 1n
const signed64 = value => BigInt.asIntN(64, value)

export function runCompute(iterations) {
  const count = typeof iterations === "bigint" ? iterations : BigInt(iterations)
  let sha = Uint32Array.from([
    0x243f6a88, 0x85a308d3, 0x13198a2e, 0x03707344,
    0xa4093822, 0x299f31d0, 0x082efa98, 0xec4e6c89,
  ])
  let state = 0x13198a2e03707344n
  let checksum = 0n
  for (let i = 0n; i < count; i++) {
    sha = sha256(sha)
    const alternate = i % 3n === 0n
    const nfa = alternate ? ALTERNATIVE : NESTED
    const sample = i + BigInt(sha[0]) + BigInt(sha[7])
    if (regexMatch(nfa, sample, alternate)) {
      checksum = signed64(checksum + i + 1n)
    }
    state = signed64(state * 6364136223846793005n + 1442695040888963407n)
    checksum = signed64(checksum + (state ^ BigInt(sha[0])))
  }
  let fold = 0n
  for (const word of sha) {
    fold = signed64(fold * 33n + BigInt(word))
  }
  return signed64(checksum ^ fold ^ state)
}

export function mathKernel(iterations) {
  const count = typeof iterations === "bigint" ? Number(iterations) : iterations
  let acc = 0.0
  for (let i = 0; i < count; i++) {
    const x = i * 0.000001 + 0.25
    acc = acc + Math.sin(x) * 0.5 + Math.cos(x) * 0.25 +
      Math.exp(Math.log(x)) * 0.125 + Math.sqrt(x) * 0.0625 +
      Math.pow(x, 1.5) * 0.03125
  }
  return acc
}

export const MINIMAL = 42n
