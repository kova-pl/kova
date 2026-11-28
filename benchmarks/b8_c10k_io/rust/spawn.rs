use std::{
    env,
    sync::{
        atomic::{AtomicU8, AtomicU64, AtomicUsize, Ordering},
        mpsc, Barrier,
    },
    thread,
    time::Instant,
};

const WORKERS: usize = 4;
const SPAWNED: u8 = 0;
const WAITING: u8 = 1;

struct Task {
    state: AtomicU8,
    value: AtomicU64,
}

fn batch(count: usize) -> u64 {
    let tasks: Vec<_> = (0..count)
        .map(|_| Task {
            state: AtomicU8::new(SPAWNED),
            value: AtomicU64::new(0),
        })
        .collect();
    let next = AtomicUsize::new(0);
    let (results_tx, results_rx) = mpsc::channel();
    let barrier = Barrier::new(WORKERS);
    thread::scope(|scope| {
        for _ in 0..WORKERS {
            let results_tx = results_tx.clone();
            let tasks = &tasks;
            let next = &next;
            let barrier = &barrier;
            scope.spawn(move || {
                loop {
                    let index = next.fetch_add(1, Ordering::Relaxed);
                    if index >= count {
                        break;
                    }
                    let task = &tasks[index];
                    if task.state.load(Ordering::Relaxed) != SPAWNED {
                        unreachable!("task already started");
                    }
                    let i = index as u64;
                    let value = (i * i * 17 + i * 31 + 7) % 1000003;
                    task.value.store(value, Ordering::Relaxed);
                    task.state.store(WAITING, Ordering::Relaxed);
                    results_tx.send(value).unwrap();
                }
                barrier.wait();
            });
        }
    });
    drop(results_tx);
    results_rx.iter().sum()
}

fn main() {
    let (count, expected) = match env::var("B8_TASKS").as_deref() {
        Ok("1000") => (1000, 454645343),
        Ok("10000") => (10000, 4966622851),
        _ => panic!("B8_TASKS must be 1000 or 10000"),
    };
    let start = Instant::now();
    let sum = batch(count);
    let elapsed = start.elapsed();
    assert_eq!(sum, expected);
    println!("spawn {} {count} {sum}", elapsed.as_nanos());
}
