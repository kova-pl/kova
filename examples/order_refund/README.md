# Order and refund example (RFC 0059 R2)

Run `python3 examples/order_refund/verify.py /path/to/kova` from the repository.
The verifier also compiles `dto.kova.in`: it aggregates email and token format
errors with `std.validate.ValidationErrors`, rejects a syntactically valid but
non-positive amount, and converts a valid input. Error paths, codes and fixed
messages are tested, including serialized output with sensitive values absent.
Email uniqueness, authentication and inventory checks belong to the caller.
The example supplies fixed order and user IDs and USD; it does not persist or
authenticate the submitted email or token.
The aggregate owns one order. Call `money` with positive minor units, then
`open_order`. Only `handle` advances the order and emits a versioned event.
The caller retains the original order on rejection. Cancellation requires an
unpaid order. Payment settles the full total once. Refunds consume remaining
credit before or after shipping. A full refund prevents a new shipment.

## Replay contract for KOV-1987

Each contiguous case in `input.csv` starts with unpaid order 11, user 22,
total 3 USD minor units (100 for case `r23`), zero refunded and version 0. IDs are raw numbers.
Version is the caller's expected version. Empty amount/currency means no money
argument. Read `expected.csv` in lockstep. Each row gives the emitted event or
rejection and post-command snapshot. Only Paid, Shipped, Canceled and Refunded
advance the version. RejectedCanceled denotes an already canceled order.
No compiler or generated declarations are needed to read either fixture.

The verifier also checks type-swapped arguments and all 125 three-command
sequences over pay 3, ship, cancel, refund 1 and refund 2 at the current
version in USD. A Python credit ledger computes the independent expectations.
This bounds evidence to those prefixes and the fixed examples. Arbitrary
histories, the full integer and currency ranges, storage atomicity, concurrent
writers, external settlement and delivery are unproved.

The `r23` replay separates two invariants: each individual refund must be at
most the paid amount, and cumulative refunds must be at most the paid amount.
Both 60-unit requests satisfy the individual bound against the 100-unit payment.
The first refund advances version 1 to 2; accepting the second at version 2
would bring cumulative refunds to 120, so it is rejected as `OverRefund` and
the snapshot remains at version 2 with 60 refunded. This fixture demonstrates
the counterexample; the bounded trace enumeration is not a general proof.
