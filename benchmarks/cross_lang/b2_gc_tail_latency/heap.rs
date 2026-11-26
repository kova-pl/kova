use crate::order::{format_order, order_fixture, parse_order};
use std::{
    io::{self, Write},
    time::Instant,
};

struct Node {
    next: Option<Box<Node>>,
    id: u64,
    payload: [u64; 126],
}

pub fn run_heap() {
    assert_eq!(size_of::<Node>(), 1024);
    let mut head = None;
    let payload = std::array::from_fn(|i| (i + 1) as u64);
    for id in 0..262144 {
        head = Some(Box::new(Node {
            next: head,
            id,
            payload,
        }));
    }
    let sku = "sku-".to_owned() + &"abcdefghijkl".repeat(21);
    let fixtures: [String; 32] = std::array::from_fn(|i| {
        let i = i as u32;
        order_fixture(100000 + i, &sku, 10 + i % 9, 10000 + i)
    });
    let mut latencies = vec![0; 50000];
    let mut checksum = 0u64;
    let start = Instant::now();
    for (request, latency) in latencies.iter_mut().enumerate() {
        let before = Instant::now();
        let mut request_checksum = 0u64;
        for line in 0..32 {
            let parsed = parse_order(&fixtures[(request + line) % 32]).expect("bad fixture");
            let body = format_order(&parsed);
            let mut hash = 0u32;
            for b in body.bytes() {
                hash = hash.wrapping_mul(31).wrapping_add(u32::from(b));
            }
            request_checksum += u64::from(hash);
        }
        *latency = before.elapsed().as_nanos();
        checksum += request_checksum;
    }
    let elapsed = start.elapsed().as_nanos();
    let mut graph_checksum = 0;
    let mut count = 0;
    // Drop each node iteratively. A recursive Box chain would exhaust the stack.
    while let Some(mut node) = head {
        graph_checksum += node.id + node.payload[node.id as usize % 126];
        count += 1;
        head = node.next.take();
    }
    assert_eq!(count, 262144);
    let mut out = io::BufWriter::new(io::stdout().lock());
    writeln!(out, "heap {elapsed} {graph_checksum} {checksum} -1").unwrap();
    for latency in latencies {
        writeln!(out, "{latency}").unwrap();
    }
    out.flush().unwrap();
}
