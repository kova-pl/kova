use std::alloc::{GlobalAlloc, Layout, System};
use std::cell::Cell;
use std::fmt::Write;
use std::hint::black_box;
use std::rc::Rc;
use std::time::Instant;

const VALUES: usize = 1024;
const STRINGS: usize = 256;

thread_local! {
    static ALLOCATIONS: Cell<u64> = const { Cell::new(0) };
}

struct CountingAllocator;

unsafe impl GlobalAlloc for CountingAllocator {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        ALLOCATIONS.with(|count| count.set(count.get() + 1));
        unsafe { System.alloc(layout) }
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        ALLOCATIONS.with(|count| count.set(count.get() + 1));
        unsafe { System.alloc_zeroed(layout) }
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, size: usize) -> *mut u8 {
        ALLOCATIONS.with(|count| count.set(count.get() + 1));
        unsafe { System.realloc(ptr, layout, size) }
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        unsafe { System.dealloc(ptr, layout) }
    }
}

#[global_allocator]
static ALLOCATOR: CountingAllocator = CountingAllocator;

struct Item {
    sku: String,
    qty: i64,
    keep: bool,
    // The appended audit item shares the record description.
    payload: Option<String>,
    zones: Vec<i64>,
}

struct Record {
    id: i64,
    status: String,
    currency: String,
    description: String,
    active: bool,
    tags: Vec<String>,
    items: Vec<Item>,
}

// This reader accepts the ordered fixture schema and its JSON string escapes.
struct Parser<'a>(&'a str);

impl Parser<'_> {
    fn whitespace(&mut self) {
        self.0 = self.0.trim_start_matches([' ', '\t', '\r', '\n']);
    }

    fn take(&mut self, token: &str) -> bool {
        self.whitespace();
        if let Some(rest) = self.0.strip_prefix(token) {
            self.0 = rest;
            true
        } else {
            false
        }
    }

    fn expect(&mut self, token: &str) {
        assert!(self.take(token), "expected token {token:?}");
    }

    fn field(&mut self, key: &str) {
        self.expect(key);
        self.expect(":");
    }

    fn integer(&mut self) -> i64 {
        self.whitespace();
        let sign = usize::from(self.0.starts_with('-'));
        let digits = self.0[sign..]
            .bytes()
            .take_while(u8::is_ascii_digit)
            .count();
        let (number, rest) = self.0.split_at(sign + digits);
        assert!(
            digits <= 1 || !number[sign..].starts_with('0'),
            "leading zero"
        );
        self.0 = rest;
        number.parse().expect("expected a fixture integer")
    }

    fn boolean(&mut self) -> bool {
        if self.take("true") {
            return true;
        }
        self.expect("false");
        false
    }

    fn string(&mut self) -> String {
        self.expect("\"");
        let mut out = String::new();
        loop {
            // An ASCII delimiter cannot fall inside a UTF-8 code point.
            let end = self
                .0
                .bytes()
                .position(|c| c == b'"' || c == b'\\' || c < 32)
                .expect("unclosed JSON string");
            out.push_str(&self.0[..end]);
            match self.0.as_bytes()[end] {
                b'"' => {
                    self.0 = &self.0[end + 1..];
                    return out;
                }
                b'\\' => {
                    let escape = *self.0.as_bytes().get(end + 1).expect("incomplete escape");
                    out.push(match escape {
                        b'"' | b'\\' | b'/' => char::from(escape),
                        b'n' => '\n',
                        b'r' => '\r',
                        b't' => '\t',
                        b'b' => '\u{8}',
                        b'f' => '\u{c}',
                        _ => panic!("unsupported JSON escape"),
                    });
                    self.0 = &self.0[end + 2..];
                }
                _ => panic!("unescaped control character"),
            }
        }
    }

    fn array<T>(&mut self, mut element: impl FnMut(&mut Self) -> T) -> Vec<T> {
        let mut items = Vec::new();
        self.expect("[");
        if !self.take("]") {
            loop {
                items.push(element(self));
                if self.take("]") {
                    break;
                }
                self.expect(",");
            }
        }
        items
    }

    fn item(&mut self) -> Item {
        self.expect("{");
        self.field("\"sku\"");
        let sku = self.string();
        self.expect(",");
        self.field("\"qty\"");
        let qty = self.integer();
        self.expect(",");
        self.field("\"keep\"");
        let keep = self.boolean();
        self.expect(",");
        self.field("\"payload\"");
        let payload = Some(self.string());
        self.expect(",");
        self.field("\"zones\"");
        let zones = self.array(|p| p.integer());
        self.expect("}");
        Item {
            sku,
            qty,
            keep,
            payload,
            zones,
        }
    }

    fn record(&mut self) -> Record {
        self.expect("{");
        self.field("\"id\"");
        let id = self.integer();
        self.expect(",");
        self.field("\"status\"");
        let status = self.string();
        self.expect(",");
        self.field("\"currency\"");
        let currency = self.string();
        self.expect(",");
        self.field("\"description\"");
        let description = self.string();
        self.expect(",");
        self.field("\"active\"");
        let active = self.boolean();
        self.expect(",");
        self.field("\"tags\"");
        let tags = self.array(|p| p.string());
        self.expect(",");
        self.field("\"items\"");
        let items = self.array(|p| p.item());
        self.expect("}");
        Record {
            id,
            status,
            currency,
            description,
            active,
            tags,
            items,
        }
    }
}

fn transform(r: &mut Record) -> i64 {
    let status = if r.status == "new" && r.active {
        "processed"
    } else {
        "queued"
    };
    r.status.clear();
    r.status.push_str(status);
    r.description.push_str(" | validated");
    r.active = !r.active;
    r.tags.push("audited".into());

    let mut sum = r.id;
    r.items.retain_mut(|item| {
        if item.keep {
            item.qty += r.id % 7;
            item.payload.as_mut().unwrap().push_str(" | checked");
            sum += item.qty + item.zones.iter().sum::<i64>();
        }
        item.keep
    });
    r.items.push(Item {
        sku: "audit".into(),
        qty: 1,
        keep: true,
        payload: None,
        zones: Vec::new(),
    });
    sum + 1
}

fn write_string(out: &mut String, text: &str) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            _ => out.push(ch),
        }
    }
    out.push('"');
}

fn serialize(r: &Record) -> String {
    let mut out = String::with_capacity(512);
    write!(out, "{{\"id\":{},\"status\":", r.id).unwrap();
    write_string(&mut out, &r.status);
    out.push_str(",\"currency\":");
    write_string(&mut out, &r.currency);
    out.push_str(",\"description\":");
    write_string(&mut out, &r.description);
    write!(out, ",\"active\":{},\"tags\":[", r.active).unwrap();
    for (i, tag) in r.tags.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        write_string(&mut out, tag);
    }
    out.push_str("],\"items\":[");
    for (i, item) in r.items.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        out.push_str("{\"sku\":");
        write_string(&mut out, &item.sku);
        write!(
            out,
            ",\"qty\":{},\"keep\":{},\"payload\":",
            item.qty, item.keep
        )
        .unwrap();
        write_string(&mut out, item.payload.as_deref().unwrap_or(&r.description));
        out.push_str(",\"zones\":[");
        for (j, zone) in item.zones.iter().enumerate() {
            if j > 0 {
                out.push(',');
            }
            write!(out, "{zone}").unwrap();
        }
        out.push(']');
        out.push('}');
    }
    out.push_str("]}\n");
    out
}

fn json_work(path: &str, count: usize) {
    let before = ALLOCATIONS.with(Cell::get);
    let start = Instant::now();
    let fixture = std::fs::read_to_string(path).expect("read fixture");
    let mut p = Parser(&fixture);
    let mut hash = 14695981039346656037_u64;
    let mut sum = 0;
    for _ in 0..count {
        let mut record = p.record();
        sum += transform(&mut record);
        for byte in serialize(&record).bytes() {
            hash = (hash ^ u64::from(byte)).wrapping_mul(1099511628211);
        }
    }
    p.whitespace();
    assert!(p.0.is_empty(), "wrong fixture record count");
    drop(fixture);
    let elapsed = start.elapsed().as_nanos();
    let allocations = ALLOCATIONS.with(Cell::get) - before;
    println!("json {hash} {sum} {elapsed} {allocations}");
}

fn sample(values: &[i64], payload: &[String], index: usize) -> i64 {
    let s = &payload[index % STRINGS];
    values[index] + s.len() as i64 + i64::from(*s.as_bytes().last().unwrap())
}

fn clone_fork_values(values: &Rc<[i64]>) -> Rc<[i64]> {
    let mut snapshot = Rc::clone(values);
    let _copy = Rc::make_mut(&mut snapshot);
    snapshot
}

fn validate_fork_snapshot(values: &Rc<[i64]>) {
    let expected = values.to_vec();
    let mut snapshot = clone_fork_values(values);
    const CHANGED: usize = 17;
    const DELTA: i64 = 7;
    Rc::make_mut(&mut snapshot)[CHANGED] += DELTA;
    black_box(&snapshot[..]);
    for (index, value) in snapshot.iter().enumerate() {
        let want = expected[index] + if index == CHANGED { DELTA } else { 0 };
        assert_eq!(*value, want, "fork snapshot did not copy every element");
    }
    for (index, value) in values.iter().enumerate() {
        assert_eq!(*value, expected[index], "fork changed the original");
    }
}

fn cow_work(phase: &str, count: usize) {
    assert!(matches!(
        phase,
        "unique_inplace" | "shared_read" | "fork_write"
    ));
    let mut values: Rc<[i64]> = (0..VALUES as i64).map(|i| 3 * i + 1).collect();
    let payload: Vec<_> = (0..STRINGS)
        .map(|i| {
            if i % 2 == 0 {
                format!("slot-{i}")
            } else {
                format!("slot-{i}-retained warehouse payload for inventory reconciliation and carrier handoff")
            }
        })
        .collect();
    if phase == "fork_write" {
        validate_fork_snapshot(&values);
    }
    let before = ALLOCATIONS.with(Cell::get);
    let start = Instant::now();
    let mut sum = 0;
    for i in 0..count {
        let index = (i * 17 + 5) % VALUES;
        let delta = (i % 13 + 1) as i64;
        match phase {
            "unique_inplace" => {
                Rc::make_mut(&mut values)[index] += delta;
                sum += sample(&values, &payload, index);
            }
            "shared_read" => {
                for consumer in 0..4 {
                    sum += sample(&values, &payload, (index + consumer * 257) % VALUES);
                }
            }
            _ => {
                let original = values[index];
                let mut snapshot = clone_fork_values(&values);
                Rc::make_mut(&mut snapshot)[index] += delta;
                let fork = black_box(snapshot.as_ref());
                sum += sample(fork, &payload, index) + fork[(index + 1) % VALUES] + values[index];
                assert_eq!(values[index], original, "fork changed the original");
            }
        }
    }
    let elapsed = start.elapsed().as_nanos();
    let allocations = ALLOCATIONS.with(Cell::get) - before;
    println!("{phase} {sum} {elapsed} {allocations}");
}

fn main() {
    let mut args = std::env::args().skip(1);
    let phase = args.next().expect("expected phase");
    let count: usize = args
        .next()
        .expect("expected count")
        .parse()
        .expect("invalid count");
    assert!(count > 0);
    if phase == "json" {
        json_work(&args.next().expect("expected JSON fixture path"), count);
    } else {
        cow_work(&phase, count);
    }
}
