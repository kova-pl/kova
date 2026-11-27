use std::{
    collections::HashMap,
    ffi::{c_int, c_void},
    io::{self, Read, Write},
    net::{TcpListener, TcpStream},
    os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd},
    ptr,
};

// Darwin's kevent64_s has naturally aligned fields, unlike struct kevent.
#[repr(C)]
#[derive(Clone, Copy, Default)]
struct Event {
    ident: u64,
    filter: i16,
    flags: u16,
    fflags: u32,
    data: i64,
    udata: u64,
    ext: [u64; 2],
}

unsafe extern "C" {
    fn kqueue() -> c_int;
    fn kevent64(
        queue: c_int,
        changes: *const Event,
        change_count: c_int,
        events: *mut Event,
        event_count: c_int,
        flags: u32,
        timeout: *const c_void,
    ) -> c_int;
}

const READ: i16 = -1;
const WRITE: i16 = -2;
const TIMER: i16 = -7;
const ADD: u16 = 0x0001;
const ENABLE: u16 = 0x0004;
const ONESHOT: u16 = 0x0010;
const DISPATCH: u16 = 0x0080;
const ERROR: u16 = 0x4000;

struct Queue(OwnedFd);

impl Queue {
    fn new() -> io::Result<Self> {
        let fd = unsafe { kqueue() };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        // kqueue returned a new descriptor owned by this process.
        Ok(Self(unsafe { OwnedFd::from_raw_fd(fd) }))
    }

    fn poll(&self, changes: &[Event], events: &mut [Event]) -> io::Result<usize> {
        let fd = self.0.as_raw_fd();
        loop {
            // Both buffers have the given lengths, and a null timeout blocks
            // only when an event output buffer is supplied.
            let count = unsafe {
                kevent64(
                    fd,
                    changes.as_ptr(),
                    changes.len() as c_int,
                    events.as_mut_ptr(),
                    events.len() as c_int,
                    0,
                    ptr::null(),
                )
            };
            if count >= 0 {
                return Ok(count as usize);
            }
            let err = io::Error::last_os_error();
            if err.kind() != io::ErrorKind::Interrupted {
                return Err(err);
            }
        }
    }

    fn arm(&self, fd: RawFd, filter: i16, flags: u16, data: i64) -> io::Result<()> {
        let change = Event {
            ident: fd as u64,
            filter,
            flags,
            data,
            ..Event::default()
        };
        self.poll(&[change], &mut [])?;
        Ok(())
    }
}

// One bodyless request at a time. Each connection is armed for exactly
// one filter while reading, waiting on its timer, or writing.
struct Connection {
    socket: TcpStream,
    request: [u8; 512],
    used: usize,
    seed: Option<u32>,
    response: Vec<u8>,
    sent: usize,
}

impl Connection {
    fn new(socket: TcpStream) -> io::Result<Self> {
        socket.set_nonblocking(true)?;
        socket.set_nodelay(true)?;
        Ok(Self {
            socket,
            request: [0; 512],
            used: 0,
            seed: None,
            response: Vec::with_capacity(192),
            sent: 0,
        })
    }

    fn arm(&self, queue: &Queue, filter: i16, flags: u16, data: i64) -> io::Result<bool> {
        queue.arm(self.socket.as_raw_fd(), filter, flags, data)?;
        Ok(true)
    }

    fn read_request(&mut self, queue: &Queue) -> io::Result<bool> {
        while self.used < self.request.len() {
            match self.socket.read(&mut self.request[self.used..]) {
                Ok(0) => return Ok(false),
                Ok(n) => self.used += n,
                Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
                Err(err) if err.kind() == io::ErrorKind::WouldBlock => {
                    return self.arm(queue, READ, ENABLE, 0);
                }
                Err(err) => return Err(err),
            }
            let request = &self.request[..self.used];
            let Some(end) = request.windows(4).position(|bytes| bytes == b"\r\n\r\n") else {
                continue;
            };
            if end + 4 != self.used {
                return Ok(false);
            }
            if request.starts_with(b"GET /heartbeat HTTP/1.1\r\n") {
                self.seed = None;
                return self.respond(queue);
            }
            let Some(line) = request.windows(2).position(|bytes| bytes == b"\r\n") else {
                return Ok(false);
            };
            let Some(seed) = request[..line]
                .strip_prefix(b"GET /io?")
                .and_then(|target| target.strip_suffix(b" HTTP/1.1"))
                .filter(|seed| seed.len() == 5 && seed.iter().all(u8::is_ascii_digit))
                .and_then(|seed| std::str::from_utf8(seed).ok()?.parse().ok())
                .filter(|seed| (12345..=12352).contains(seed))
            else {
                return Ok(false);
            };
            self.seed = Some(seed);
            // With no unit flags, kqueue timer data is in milliseconds.
            return self.arm(queue, TIMER, ADD | ONESHOT, 5);
        }
        Ok(false)
    }

    fn respond(&mut self, queue: &Queue) -> io::Result<bool> {
        let checksum_body;
        let body = match self.seed {
            Some(seed) => {
                checksum_body = format!(r#"{{"checksum":{}}}"#, (seed * 6789 + 17) % 1000003);
                checksum_body.as_str()
            }
            None => r#"{"ok":true}"#,
        };
        self.response.clear();
        write!(
            self.response,
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: keep-alive\r\n\r\n{body}",
            body.len()
        )?;
        self.sent = 0;
        self.flush_response(queue)
    }

    fn flush_response(&mut self, queue: &Queue) -> io::Result<bool> {
        while self.sent < self.response.len() {
            match self.socket.write(&self.response[self.sent..]) {
                Ok(0) => return Ok(false),
                Ok(n) => self.sent += n,
                Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
                Err(err) if err.kind() == io::ErrorKind::WouldBlock => {
                    return self.arm(queue, WRITE, ADD | ONESHOT, 0);
                }
                Err(err) => return Err(err),
            }
        }
        self.used = 0;
        self.arm(queue, READ, ENABLE, 0)
    }
}

fn main() -> io::Result<()> {
    let listener = TcpListener::bind("127.0.0.1:0")?;
    listener.set_nonblocking(true)?;
    let listener_fd = listener.as_raw_fd();
    let queue = Queue::new()?;
    queue.arm(listener_fd, READ, ADD, 0)?;
    let mut connections = HashMap::new();
    println!("ready {}", listener.local_addr()?.port());
    io::stdout().flush()?;

    let mut events = [Event::default(); 128];
    loop {
        let count = queue.poll(&[], &mut events)?;
        for event in &events[..count] {
            if event.flags & ERROR != 0 {
                return Err(io::Error::from_raw_os_error(event.data as i32));
            }
            let fd = event.ident as RawFd;
            if fd == listener_fd {
                loop {
                    match listener.accept() {
                        Ok((socket, _)) => {
                            let conn = Connection::new(socket)?;
                            let fd = conn.socket.as_raw_fd();
                            conn.arm(&queue, READ, ADD | DISPATCH, 0)?;
                            connections.insert(fd, conn);
                        }
                        Err(err) if err.kind() == io::ErrorKind::WouldBlock => break,
                        Err(err)
                            if matches!(
                                err.kind(),
                                io::ErrorKind::Interrupted | io::ErrorKind::ConnectionAborted
                            ) => {}
                        Err(err) => return Err(err),
                    }
                }
                continue;
            }
            let conn = connections
                .get_mut(&fd)
                .expect("event without a connection");
            let result = match event.filter {
                READ => conn.read_request(&queue),
                TIMER => conn.respond(&queue),
                WRITE => conn.flush_response(&queue),
                _ => unreachable!("unregistered filter"),
            };
            match result {
                Ok(true) => continue,
                Ok(false) => {}
                Err(err)
                    if matches!(
                        err.kind(),
                        io::ErrorKind::ConnectionReset
                            | io::ErrorKind::ConnectionAborted
                            | io::ErrorKind::BrokenPipe
                    ) => {}
                Err(err) => eprintln!("connection {fd}: {err}"),
            }
            connections.remove(&fd);
        }
    }
}
