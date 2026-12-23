const SHA_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

fn rotr(x: u32, n: u32) -> u32 {
    (x >> n) | (x << (32 - n))
}

fn sha256(input: [u32; 8]) -> [u32; 8] {
    let iv = [
        0x6a09e667u32, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let mut w = [
        input[0], input[1], input[2], input[3], input[4], input[5], input[6], input[7],
        0x80000000, 0, 0, 0, 0, 0, 0, 256,
    ];
    let mut a = iv[0];
    let mut b = iv[1];
    let mut c = iv[2];
    let mut d = iv[3];
    let mut e = iv[4];
    let mut f = iv[5];
    let mut g = iv[6];
    let mut h = iv[7];
    for i in 0..64usize {
        let slot = i % 16;
        if i >= 16 {
            let x = w[(slot + 1) % 16];
            let y = w[(slot + 14) % 16];
            let s0 = rotr(x, 7) ^ rotr(x, 18) ^ (x >> 3);
            let s1 = rotr(y, 17) ^ rotr(y, 19) ^ (y >> 10);
            w[slot] = w[slot].wrapping_add(s0).wrapping_add(w[(slot + 9) % 16]).wrapping_add(s1);
        }
        let s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        let choose = (e & f) ^ (!e & g);
        let t1 = h.wrapping_add(s1).wrapping_add(choose).wrapping_add(SHA_K[i]).wrapping_add(w[slot]);
        let s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        let majority = (a & b) ^ (a & c) ^ (b & c);
        let t2 = s0.wrapping_add(majority);
        h = g;
        g = f;
        f = e;
        e = d.wrapping_add(t1);
        d = c;
        c = b;
        b = a;
        a = t1.wrapping_add(t2);
    }
    [
        iv[0].wrapping_add(a), iv[1].wrapping_add(b), iv[2].wrapping_add(c), iv[3].wrapping_add(d),
        iv[4].wrapping_add(e), iv[5].wrapping_add(f), iv[6].wrapping_add(g), iv[7].wrapping_add(h),
    ]
}

#[derive(Clone, Copy)]
struct Nfa {
    symbols: [i64; 6],
    first: [i64; 6],
    second: [i64; 6],
    accept: i64,
}

fn regex_graph(alternate: bool) -> Nfa {
    if alternate {
        Nfa {
            symbols: [0, 97, 98, 97, 99, -1],
            first: [1, 2, 4, 4, 5, 0],
            second: [3, 0, 0, 0, 0, 0],
            accept: 5,
        }
    } else {
        Nfa {
            symbols: [97, 0, 0, 98, -1, -1],
            first: [1, 0, 0, 4, 0, 0],
            second: [0, 2, 3, 0, 0, 0],
            accept: 4,
        }
    }
}

fn closure(nfa: Nfa, seed: i64) -> i64 {
    let mut states = seed;
    let mut previous = 0;
    while previous != states {
        previous = states;
        for s in 0..6usize {
            if (previous & (1 << s)) != 0 && nfa.symbols[s] == 0 {
                states |= (1 << nfa.first[s]) | (1 << nfa.second[s]);
            }
        }
    }
    states
}

fn regex_match(nfa: Nfa, sample: i64, alternate: bool) -> bool {
    let length = if alternate { 2 + sample % 2 } else { 128 + sample % 64 };
    let mut states = closure(nfa, 1);
    for pos in 0..length {
        let ch = if pos == length - 1 {
            if sample % 5 == 0 { 120 } else if alternate { 99 } else { 98 }
        } else if alternate && pos == 1 {
            98
        } else {
            97
        };
        let mut next = 0;
        for s in 0..6usize {
            if (states & (1 << s)) != 0 && nfa.symbols[s] == ch {
                next |= 1 << nfa.first[s];
            }
        }
        states = closure(nfa, next);
    }
    (states & (1 << nfa.accept)) != 0
}

#[no_mangle]
pub extern "C" fn compute(iterations: i64) -> i64 {
    let mut sha = [
        0x243f6a88u32, 0x85a308d3, 0x13198a2e, 0x03707344,
        0xa4093822, 0x299f31d0, 0x082efa98, 0xec4e6c89,
    ];
    let nested = regex_graph(false);
    let alternative = regex_graph(true);
    let mut state: i64 = 0x13198a2e03707344;
    let mut checksum: i64 = 0;
    for i in 0..iterations {
        sha = sha256(sha);
        let alternate = i % 3 == 0;
        let nfa = if alternate { alternative } else { nested };
        let sample = i + i64::from(sha[0]) + i64::from(sha[7]);
        if regex_match(nfa, sample, alternate) {
            checksum = checksum.wrapping_add(i + 1);
        }
        state = state.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        checksum = checksum.wrapping_add(state ^ i64::from(sha[0]));
    }
    let mut fold: i64 = 0;
    for word in sha {
        fold = fold.wrapping_mul(33).wrapping_add(i64::from(word));
    }
    // Keep the exported result observable to the host and prevent workload DCE.
    core::hint::black_box(checksum ^ fold ^ state)
}

#[no_mangle]
pub extern "C" fn math_kernel(iterations: i64) -> f64 {
    let mut acc = 0.0f64;
    for i in 0..iterations {
        let x = (i as f64) * 0.000001 + 0.25;
        acc = acc + x.sin() * 0.5 + x.cos() * 0.25 + x.ln().exp() * 0.125 +
            x.sqrt() * 0.0625 + x.powf(1.5) * 0.03125;
    }
    core::hint::black_box(acc)
}
