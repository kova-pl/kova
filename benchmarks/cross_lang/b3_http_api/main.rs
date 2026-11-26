#[path = "../order/order.rs"]
mod order;

use order::{format_order, parse_order};
use std::{
    env,
    io::{self, BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    sync::Arc,
    thread,
    time::Duration,
};

fn invalid() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "invalid HTTP framing")
}

// One synchronous HTTP/1.1 connection per worker. The benchmark does not pipeline.
fn serve(stream: TcpStream) -> io::Result<()> {
    stream.set_nodelay(true)?;
    stream.set_read_timeout(Some(Duration::from_secs(10)))?;
    stream.set_write_timeout(Some(Duration::from_secs(10)))?;
    let mut reader = BufReader::new(stream);
    loop {
        let mut headers = String::new();
        if (&mut reader).take(4097).read_line(&mut headers)? == 0 {
            return Ok(());
        }
        let line_end = headers.len();
        if !headers.ends_with("\r\n") || line_end > 4096 {
            return Err(invalid());
        }
        loop {
            let old = headers.len();
            let got = (&mut reader)
                .take((4097 - old) as u64)
                .read_line(&mut headers)?;
            if got == 0 || headers.len() > 4096 || !headers.ends_with("\r\n") {
                return Err(invalid());
            }
            if got == 2 {
                break;
            }
        }
        let mut request_line = headers[..line_end - 2].split(' ');
        let method = request_line.next().ok_or_else(invalid)?;
        let target = request_line.next().ok_or_else(invalid)?;
        if request_line.next() != Some("HTTP/1.1") || request_line.next().is_some() {
            return Err(invalid());
        }
        let (mut length, mut host, mut keep) = (None, false, true);
        for line in headers[line_end..headers.len() - 2].split_terminator("\r\n") {
            let (name, value) = line.split_once(':').ok_or_else(invalid)?;
            let value = value.trim();
            if name.eq_ignore_ascii_case("content-length") {
                if length.is_some() {
                    return Err(invalid());
                }
                length = Some(value.parse::<usize>().map_err(|_| invalid())?);
            } else if name.eq_ignore_ascii_case("transfer-encoding") {
                return Err(invalid());
            } else if name.eq_ignore_ascii_case("host") {
                if host || value.is_empty() {
                    return Err(invalid());
                }
                host = true;
            } else if name.eq_ignore_ascii_case("connection") {
                keep = !value
                    .split(',')
                    .any(|part| part.trim().eq_ignore_ascii_case("close"));
            }
        }
        if !host {
            return Err(invalid());
        }
        let length = length.unwrap_or(0);
        if length > 300 {
            return Err(invalid());
        }
        let mut buf = [0u8; 300];
        reader.read_exact(&mut buf[..length])?;
        let body;
        let (status, content_type, content) = if (method, target) != ("POST", "/orders") {
            ("404 Not Found", "text/plain; charset=utf-8", "not found")
        } else if let Some(order) = std::str::from_utf8(&buf[..length])
            .ok()
            .and_then(parse_order)
        {
            body = format_order(&order);
            ("201 Created", "application/json", body.as_str())
        } else {
            (
                "400 Bad Request",
                "text/plain; charset=utf-8",
                "invalid order",
            )
        };
        let connection = if keep { "keep-alive" } else { "close" };
        let wire = format!(
            "HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: {connection}\r\n\r\n{content}",
            content.len()
        );
        reader.get_mut().write_all(wire.as_bytes())?;
        if !keep {
            return Ok(());
        }
    }
}

fn main() -> io::Result<()> {
    let listener = Arc::new(TcpListener::bind("127.0.0.1:0")?);
    let workers = env::var("BENCH_HTTP_WORKERS")
        .expect("missing HTTP worker count")
        .parse()
        .unwrap();
    println!("ready {}", listener.local_addr()?.port());
    let threads: Vec<_> = (0..workers)
        .map(|_| {
            let listener = Arc::clone(&listener);
            thread::spawn(move || loop {
                if let Ok((stream, _)) = listener.accept() {
                    // Connection-scoped I/O failures leave the listener available.
                    let _ = serve(stream);
                }
            })
        })
        .collect();
    for worker in threads {
        worker.join().unwrap();
    }
    Ok(())
}
