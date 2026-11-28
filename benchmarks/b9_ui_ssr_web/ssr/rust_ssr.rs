use std::{env, fs, time::Instant};

fn escape(out: &mut String, value: &str, attribute: bool) {
    let mut start = 0;
    for (index, byte) in value.bytes().enumerate() {
        let entity = match byte {
            b'&' => "&amp;",
            b'<' => "&lt;",
            b'>' => "&gt;",
            b'"' if attribute => "&quot;",
            b'\'' if attribute => "&#39;",
            _ => continue,
        };
        out.push_str(&value[start..index]);
        out.push_str(entity);
        start = index + 1;
    }
    out.push_str(&value[start..]);
}

fn render(out: &mut String, rows: &[(String, String)], keyed: bool) {
    out.clear();
    out.push_str("<table><tbody><!--k:10-->");
    for (id, label) in rows {
        if keyed {
            out.push_str("<!--keel-row:");
            for digit in id.chars() {
                out.push('3');
                out.push(digit);
            }
            out.push_str("-->");
        }
        out.push_str("<tr><!--k:21--><td data-keel-node=\"21\" aria-label=\"");
        escape(out, label, true);
        out.push_str("\"><!--k:21-->");
        escape(out, label, false);
        out.push_str("<!--/k:21--></td><!--/k:21--></tr>");
        if keyed {
            out.push_str("<!--/keel-row-->");
        }
    }
    out.push_str("<!--/k:10--></tbody></table>");
}

fn main() {
    let args: Vec<String> = env::args().collect();
    let keyed = args[1] == "keyed";
    let iterations: usize = args[2].parse().unwrap();
    let warmup: usize = args[3].parse().unwrap();
    let rows: Vec<_> = (1001..=2000)
        .map(|id| (id.to_string(), format!("{id} <script>&\"'")))
        .collect();
    let mut out = String::with_capacity(256 * 1024);
    for _ in 0..warmup {
        render(&mut out, &rows, keyed);
    }
    let samples: Vec<_> = (0..iterations)
        .map(|_| {
            let start = Instant::now();
            render(&mut out, &rows, keyed);
            std::hint::black_box(&out);
            start.elapsed().as_nanos()
        })
        .collect();
    fs::write(&args[4], out).unwrap();
    println!("{{\"samples_ns\":{samples:?}}}");
}
