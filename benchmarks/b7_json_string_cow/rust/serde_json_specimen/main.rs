use serde_json::{json, Value};
use std::fs;
use std::hint::black_box;
use std::time::Instant;

const FNV_OFFSET: u64 = 14695981039346656037;
const FNV_PRIME: u64 = 1099511628211;

fn fnv_update(mut checksum: u64, data: &[u8]) -> u64 {
    for byte in data {
        checksum = (checksum ^ u64::from(*byte)).wrapping_mul(FNV_PRIME);
    }
    checksum
}

fn number(value: &Value) -> i64 {
    value.as_i64().expect("fixture integer")
}

fn transform(mut record: Value, index: i64) -> (Value, i64) {
    let object = record.as_object_mut().expect("fixture record");
    let description = format!("{} | validated", object["description"].as_str().unwrap());
    let active = object["active"].as_bool().unwrap();
    let status = if object["status"] == "new" && active { "processed" } else { "queued" };
    let mut items = Vec::new();
    let mut numeric_sum = number(&object["id"]);
    for item in object["items"].as_array().unwrap() {
        if item["keep"].as_bool().unwrap() {
            let mut item = item.clone();
            let item_object = item.as_object_mut().unwrap();
            item_object["qty"] = json!(number(&item_object["qty"]) + index % 7);
            item_object["payload"] = json!(format!("{} | checked", item_object["payload"].as_str().unwrap()));
            numeric_sum += number(&item_object["qty"])
                + item_object["zones"].as_array().unwrap().iter().map(number).sum::<i64>();
            items.push(item);
        }
    }
    items.push(json!({"sku": "audit", "qty": 1, "keep": true,
        "payload": description, "zones": []}));
    numeric_sum += 1;
    object["status"] = json!(status);
    object["active"] = json!(!active);
    object["description"] = json!(description);
    object["tags"].as_array_mut().unwrap().push(json!("audited"));
    object["items"] = Value::Array(items);
    (record, numeric_sum)
}

fn main() {
    let mut args = std::env::args().skip(1);
    let workload = args.next().expect("workload");
    assert_eq!(workload, "json", "serde_json only supports the JSON workload");
    let count: usize = args
        .next()
        .expect("count")
        .parse()
        .expect("invalid count");
    assert!(count > 0);
    let path = args.next().expect("fixture path");
    assert!(args.next().is_none(), "unexpected arguments");
    let input = fs::read_to_string(path).expect("fixture");
    assert_eq!(input.lines().count(), count, "wrong fixture record count");
    let started = Instant::now();
    let mut checksum = FNV_OFFSET;
    let mut numeric_sum = 0i64;
    for (index, line) in input.lines().enumerate() {
        let record: Value = serde_json::from_str(line).expect("record JSON");
        let (record, sum) = transform(record, index as i64);
        let encoded = serde_json::to_string(&record).expect("encoded JSON");
        checksum = fnv_update(checksum, encoded.as_bytes());
        checksum = fnv_update(checksum, b"\n");
        numeric_sum += sum;
    }
    let elapsed = started.elapsed().as_nanos();
    let checksum = black_box(checksum);
    let numeric_sum = black_box(numeric_sum);
    println!("json {checksum} {numeric_sum} {elapsed} -1");
}
