use std::sync::mpsc::{self, Receiver};
use std::sync::{Condvar, Mutex};
use std::thread;
use std::time::Instant;

// std::mpsc exposes single-consumer handles and no multi-channel select.
// A shared gate turns two bounded queues into a blocking fan-in for both workers.
struct FanIn {
    receivers: Mutex<[Receiver<i64>; 2]>,
    ready: Condvar,
}

impl FanIn {
    fn published(&self) {
        let _gate = self.receivers.lock().unwrap();
        self.ready.notify_one();
    }

    fn receive(&self) -> i64 {
        let mut receivers = self.receivers.lock().unwrap();
        loop {
            for queue in receivers.iter() {
                if let Ok(value) = queue.try_recv() {
                    return value;
                }
            }
            receivers = self.ready.wait(receivers).unwrap();
        }
    }
}

fn main() {
    let (first_tx, first_rx) = mpsc::sync_channel(64);
    let (second_tx, second_rx) = mpsc::sync_channel(64);
    let input = FanIn {
        receivers: Mutex::new([first_rx, second_rx]),
        ready: Condvar::new(),
    };
    let start = Instant::now();
    let (sum, squares) = thread::scope(|scope| {
        for worker in 0..2 {
            let senders = [first_tx.clone(), second_tx.clone()];
            let fan_in = &input;
            scope.spawn(move || {
                for task in worker * 5000..(worker + 1) * 5000 {
                    for item in 1..=10 {
                        let value = task * 10 + item;
                        senders[(value % 2 != 0) as usize].send(value).unwrap();
                        fan_in.published();
                    }
                }
            });
        }
        let consumers = std::array::from_fn::<_, 2, _>(|_| {
            scope.spawn(|| {
                let (mut sum, mut squares) = (0, 0);
                for _ in 0..50000 {
                    let value = input.receive();
                    assert!((1..=100000).contains(&value));
                    sum += value;
                    squares += value * value;
                }
                (sum, squares)
            })
        });
        let [first, second] = consumers.map(|thread| thread.join().unwrap());
        (first.0 + second.0, first.1 + second.1)
    });
    let elapsed = start.elapsed().as_nanos();
    assert_eq!((sum, squares), (5000050000, 333338333350000));
    println!("fan_in {elapsed} 100000 {sum} {squares}");
}
