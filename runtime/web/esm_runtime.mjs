// Kova Web C2 minimal tree-shakeable ES2022 runtime (KOV-696).
// Enforces exact 64-bit checked integer semantics, UTF-8 byte/scalar strings,
// MVS deep value cloning, bounded Vec helpers, and deterministic KovaTrapError.

const I64_MIN = -(1n << 63n);
const I64_MAX = (1n << 63n) - 1n;
const U64_MAX = (1n << 64n) - 1n;
const UTF8_ENC = new TextEncoder();
const UTF8_DEC = new TextDecoder("utf-8", { fatal: true });

export class KovaTrapError extends Error {
  constructor(code, detail = "") {
    super(detail ? `${code}: ${detail}` : code);
    this.name = "KovaTrapError";
    this.trapCode = code;
  }
}

/*#__PURE__*/
export function trap(code, detail = "") {
  throw new KovaTrapError(code, detail);
}

function checkI64(v) {
  if (v < I64_MIN || v > I64_MAX) throw new KovaTrapError("integer_overflow");
  return v;
}

function checkU64(v) {
  if (v < 0n || v > U64_MAX) throw new KovaTrapError("unsigned_overflow");
  return v;
}

export function i64Add(a, b) { return checkI64(BigInt(a) + BigInt(b)); }
export function i64Sub(a, b) { return checkI64(BigInt(a) - BigInt(b)); }
export function i64Mul(a, b) { return checkI64(BigInt(a) * BigInt(b)); }
export function i64Neg(a) { return checkI64(-BigInt(a)); }

export function i64Div(a, b) {
  const x = BigInt(a), y = BigInt(b);
  if (y === 0n) throw new KovaTrapError("divide_by_zero");
  if (x === I64_MIN && y === -1n) throw new KovaTrapError("integer_overflow");
  return x / y;
}

export function i64Rem(a, b) {
  const x = BigInt(a), y = BigInt(b);
  if (y === 0n) throw new KovaTrapError("divide_by_zero");
  if (x === I64_MIN && y === -1n) return 0n;
  return x % y;
}

export function u64Add(a, b) { return checkU64(BigInt(a) + BigInt(b)); }
export function u64Sub(a, b) { return checkU64(BigInt(a) - BigInt(b)); }

/*#__PURE__*/
export function mvsClone(val) {
  if (val === null || typeof val !== "object") return val;
  if (Array.isArray(val)) return val.map(mvsClone);
  const copy = {};
  for (const k of Object.keys(val)) copy[k] = mvsClone(val[k]);
  return copy;
}

/*#__PURE__*/
export function Ok(val) { return { $tag: "Ok", val: mvsClone(val) }; }
/*#__PURE__*/
export function Err(err) { return { $tag: "Err", err: mvsClone(err) }; }
/*#__PURE__*/
export function Some(val) { return { $tag: "Some", val: mvsClone(val) }; }
export const None = Object.freeze({ $tag: "None" });

export function utf8ByteLen(s) {
  return BigInt(UTF8_ENC.encode(String(s)).length);
}

export function utf8Slice(s, startBig, endBig) {
  const bytes = UTF8_ENC.encode(String(s));
  const start = Number(startBig), end = Number(endBig);
  if (start < 0 || end > bytes.length || start > end) {
    throw new KovaTrapError("bounds_out_of_range");
  }
  const isCont = (b) => (b & 0xc0) === 0x80;
  if ((start < bytes.length && isCont(bytes[start])) || (end < bytes.length && isCont(bytes[end]))) {
    throw new KovaTrapError("invalid_utf8_char_boundary");
  }
  return UTF8_DEC.decode(bytes.subarray(start, end));
}

export function vecNew(items = []) {
  return items.map(mvsClone);
}

export function vecPush(vec, item) {
  vec.push(mvsClone(item));
}

export function vecGet(vec, idxBig) {
  const i = Number(idxBig);
  if (i < 0 || i >= vec.length) throw new KovaTrapError("index_out_of_bounds");
  return mvsClone(vec[i]);
}

export function vecLen(vec) {
  return BigInt(vec.length);
}
