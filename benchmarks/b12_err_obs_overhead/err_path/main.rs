use std::env;
use std::process;
use std::time::Instant;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ErrCode {
    Expected,
}

#[inline(never)]
fn leaf(index: i64, fail: bool) -> Result<i64, ErrCode> {
    if fail {
        return Err(ErrCode::Expected);
    }
    Ok(index * 3 + 7)
}

#[inline(never)]
fn middle(index: i64, fail: bool) -> Result<i64, ErrCode> {
    let value = leaf(index, fail)?;
    Ok(value)
}

#[inline(never)]
fn root(index: i64, fail: bool) -> Result<i64, ErrCode> {
    let value = middle(index, fail)?;
    Ok(value)
}

fn number(name: &str) -> i64 {
    match env::var(name).ok().and_then(|value| value.parse::<i64>().ok()) {
        Some(value) => value,
        None => {
            eprintln!("invalid or missing {name}");
            process::exit(2);
        }
    }
}

fn main() {
    let calls = number("BENCH_ERR_CALLS");
    let rate = number("BENCH_ERR_RATE");
    if calls < 0 || !(0..=100).contains(&rate) {
        process::exit(2);
    }

    let mut ok = 0i64;
    let mut errors = 0i64;
    let mut checksum = 0i64;
    let start = Instant::now();
    for index in 0..calls {
        let fail = index % 100 < rate;
        match root(index, fail) {
            Ok(value) => {
                ok += 1;
                checksum += value;
            }
            Err(ErrCode::Expected) => {
                errors += 1;
                checksum += 1;
            }
        }
    }
    let elapsed_ns = start.elapsed().as_nanos() as i64;
    println!(
        "calls={calls} rate={rate} ok={ok} err={errors} checksum={checksum} elapsed_ns={elapsed_ns}"
    );
}
