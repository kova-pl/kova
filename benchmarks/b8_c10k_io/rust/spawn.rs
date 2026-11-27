use std::{env, sync::Barrier, thread, time::Instant};

const WORKERS: usize = 4;

enum Task {
    Spawned(u64),
    Waiting(u64),
}

fn batch(count: usize) -> u64 {
    let mut tasks: Vec<_> = (0..count as u64).map(Task::Spawned).collect();
    let barrier = Barrier::new(WORKERS);
    thread::scope(|scope| {
        let workers: Vec<_> = tasks
            .chunks_mut(count / WORKERS)
            .map(|chunk| {
                let barrier = &barrier;
                scope.spawn(move || {
                    for task in &mut *chunk {
                        let Task::Spawned(i) = *task else {
                            unreachable!("task already started");
                        };
                        *task = Task::Waiting((i * i * 17 + i * 31 + 7) % 1000003);
                    }
                    barrier.wait();
                    chunk
                        .iter()
                        .map(|task| match *task {
                            Task::Waiting(value) => value,
                            Task::Spawned(_) => unreachable!("task missed the barrier"),
                        })
                        .sum::<u64>()
                })
            })
            .collect();
        workers
            .into_iter()
            .map(|worker| worker.join().unwrap())
            .sum()
    })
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
