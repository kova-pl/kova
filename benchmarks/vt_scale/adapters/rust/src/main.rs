// Async executor comparison. No OS thread per logical task.
use std::{
    env,
    io::{self, Write},
    sync::Arc,
    time::Instant,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpListener,
    runtime::Builder,
    sync::{mpsc, watch, Barrier},
    task::JoinSet,
};

fn number(name: &str) -> usize {
    let n = env::var(name).unwrap().parse().unwrap();
    assert!(n > 0);
    n
}

async fn spawn(n: usize, live: bool) {
    let (ready, mut arrivals) = mpsc::channel(if live { n } else { 1 });
    let (release_gate, gate) = watch::channel(false);
    let (out, mut values) = mpsc::channel(n);
    let mut jobs = JoinSet::new();
    let start = Instant::now();
    for i in 1..=n {
        let barrier = live.then(|| (ready.clone(), gate.clone()));
        let tx = out.clone();
        jobs.spawn(async move {
            if let Some((signal, mut rx)) = barrier {
                signal.send(()).await.unwrap();
                rx.changed().await.unwrap();
            }
            tx.send(i as u64).await.unwrap();
        });
    }
    let release = if live {
        for _ in 0..n {
            arrivals.recv().await.unwrap();
        }
        let t = Instant::now();
        release_gate.send(true).unwrap();
        Some(t)
    } else {
        None
    };
    while let Some(job) = jobs.join_next().await {
        job.unwrap();
    }
    let end = Instant::now();
    drop(out);
    let completed = values.len();
    let mut sum = 0;
    while let Some(i) = values.recv().await {
        sum += i;
    }
    println!(
        "result {} {} {} {}",
        (end - start).as_nanos(),
        completed,
        sum,
        release.map_or(0, |t| (end - t).as_nanos())
    );
}

async fn ping(n: usize) {
    let (request, mut input) = mpsc::channel(1);
    let (output, mut reply) = mpsc::channel(1);
    let pong = tokio::spawn(async move {
        while let Some(x) = input.recv().await {
            output.send(x).await.unwrap();
        }
    });
    let mut samples = Vec::with_capacity(n);
    let mut sum = 0u64;
    let start = Instant::now();
    for i in 1..=n as u64 {
        let before = Instant::now();
        request.send(i).await.unwrap();
        let value = reply.recv().await.unwrap();
        samples.push(before.elapsed().as_nanos());
        assert_eq!(i, value);
        sum += value;
    }
    let elapsed = start.elapsed().as_nanos();
    drop(request);
    pong.await.unwrap();
    let mut w = io::BufWriter::new(io::stdout());
    writeln!(w, "result {elapsed} {} {sum}", samples.len()).unwrap();
    for sample in samples {
        writeln!(w, "{sample}").unwrap();
    }
    w.flush().unwrap();
}

async fn echo(n: usize, requests: usize) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    println!("ready {}", listener.local_addr().unwrap().port());
    io::stdout().flush().unwrap();
    let gate = Arc::new(Barrier::new(n));
    let mut jobs = JoinSet::new();
    for _ in 0..n {
        let (mut conn, _) = listener.accept().await.unwrap();
        conn.set_nodelay(true).unwrap();
        let barrier = gate.clone();
        jobs.spawn(async move {
            let mut frame = [0u8; 36];
            for turn in 0..=requests {
                conn.read_exact(&mut frame).await.unwrap();
                assert_eq!(&frame[..4], &32u32.to_be_bytes());
                conn.write_all(&frame).await.unwrap();
                if turn == 0 {
                    barrier.wait().await;
                }
            }
        });
    }
    while let Some(job) = jobs.join_next().await {
        job.unwrap();
    }
}

fn main() {
    let n = number("VT_N");
    let runtime = Builder::new_multi_thread()
        .worker_threads(number("VT_WORKERS"))
        .enable_all()
        .build()
        .unwrap();
    match env::var("VT_CASE").unwrap().as_str() {
        "S1" => runtime.block_on(spawn(n, false)),
        "S2" => runtime.block_on(spawn(n, true)),
        "L1" => runtime.block_on(async {
            tokio::spawn(ping(n)).await.unwrap();
        }),
        "I1" => runtime.block_on(echo(n, number("VT_REQUESTS"))),
        _ => panic!("unknown workload"),
    }
}
