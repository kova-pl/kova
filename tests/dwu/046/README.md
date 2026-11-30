# DWU 046: `std.sync.broadcast`

The acceptance suite covers:

- bounded ring wrap with two independent FIFO subscribers;
- `Lagged(skipped)` reporting and resumption at the oldest retained value;
- tail-positioned `subscribe`, `Broadcast.clone`, and `Receiver.clone`;
- close/drain ordering and closed wakeups for parked receivers;
- receiver close and destroy during a wait, including owner teardown before the receiver resumes;
- last-receiver destroy ahead of a receive queued for the mutex after owner teardown
- `Busy` for overlapping blocking receives on one subscription and reuse after the first completes;
- owner teardown while receivers still drain buffered values;
- `recv_timeout` expiry, ready-value precedence, and timeout wakeup;
- sticky cancellation at entry and cancellation of parked `recv` and `recv_timeout`, including wait cleanup and subscription reuse
- concurrent senders and receivers observing one identical FIFO order;
- generic payloads and explicit storage teardown under `--sanitize=mem`.

`run_tests.sh` resolves `keelc`, runs `fmt --check` and `check`, then executes
the same acceptance program with regular and sanitized `keelc run`.
