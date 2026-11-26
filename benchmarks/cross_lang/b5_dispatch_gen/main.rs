use std::{
    io::{stdin, Read},
    time::Instant,
};

const ITERATIONS: u64 = 5_000_000;
trait Step {
    fn step(&self, value: u64, index: u64) -> u64;
}
struct Low;
struct High;

fn advance(value: u64, index: u64, salt: u64) -> u64 {
    ((value ^ (value >> 7)) * 33 + index + salt) & 0x7fffffff
}
impl Step for Low {
    fn step(&self, value: u64, index: u64) -> u64 {
        advance(value, index, 19)
    }
}
impl Step for High {
    fn step(&self, value: u64, index: u64) -> u64 {
        advance(value, index, 43)
    }
}

#[inline(never)]
fn dynamic(engine: &dyn Step, seed: u64) -> u64 {
    let mut acc = seed;
    for i in 0..ITERATIONS {
        acc = engine.step(acc, i);
    }
    acc
}

fn direct<T: Step>(engine: T, seed: u64) -> u64 {
    let mut acc = seed;
    for i in 0..ITERATIONS {
        acc = engine.step(acc, i);
    }
    acc
}

struct Indices(u64);
impl Iterator for Indices {
    type Item = u64;

    fn next(&mut self) -> Option<u64> {
        if self.0 == ITERATIONS {
            return None;
        }
        let i = self.0;
        self.0 += 1;
        Some(i)
    }
}

fn generated(seed: u64, salt: u64) -> u64 {
    let mut acc = seed;
    for i in Indices(0) {
        acc = advance(acc, i, salt);
    }
    acc
}

fn plain(seed: u64, salt: u64) -> u64 {
    let (mut acc, mut i) = (seed, 0);
    while i < ITERATIONS {
        acc = advance(acc, i, salt);
        i += 1;
    }
    acc
}

fn time(label: &str, f: impl FnOnce() -> u64) -> u64 {
    let start = Instant::now();
    let value = f();
    println!("{label} {} {value}", start.elapsed().as_nanos());
    value
}

fn main() {
    let mut input = [0u8; 1];
    stdin()
        .lock()
        .read_exact(&mut input)
        .expect("missing dispatch seed");
    let seed = u64::from(input[0]);
    let high = seed % 2 != 0;
    let salt = if high { 43 } else { 19 };
    let engine: &dyn Step = if high { &High } else { &Low };
    let d = time("dynamic", || dynamic(engine, seed));
    assert_eq!(
        d,
        time("direct", || if high {
            direct(High, seed)
        } else {
            direct(Low, seed)
        })
    );
    assert_eq!(d, time("generator", || generated(seed, salt)));
    assert_eq!(d, time("plain", || plain(seed, salt)));
}
