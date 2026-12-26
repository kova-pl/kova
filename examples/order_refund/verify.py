"""Compare compiled Kova output with fixed rows and a bounded accounting oracle."""
import csv
import itertools
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def fixture(name):
    with (HERE / name).open(newline="") as stream:
        return list(csv.reader(stream))[1:]


def enumerate_traces():
    # Independent accounting representation: a payment creates credit.
    alphabet = [("Pay", 3), ("Ship", 0), ("Cancel", 0), ("Refund", 1), ("Refund", 2)]
    for index, trace in enumerate(itertools.product(alphabet, repeat=3)):
        paid = shipped = canceled = False
        credit = version = 0
        for action, units in trace:
            case = f"trace{index}"
            raw = (case, 11, 22, version, action, units, "USD")
            if canceled:
                result = "RejectedCanceled"
            elif action == "Pay":
                result = "DuplicatePay" if paid else "Paid"
                if not paid:
                    paid, credit = True, units
            elif action == "Cancel":
                result = "CannotCancel" if paid else "Canceled"
                canceled = not paid
            elif not paid:
                result = "Unpaid"
            elif action == "Ship":
                result = "AlreadyShipped" if shipped else "FullyRefunded" if not credit else "Shipped"
                shipped |= bool(credit)
            elif units <= credit:
                result = "Refunded"
                credit -= units
            else:
                result = "OverRefund"
            version += result in ("Paid", "Shipped", "Canceled", "Refunded")
            state = "Unpaid"
            if paid:
                state = "Shipped" if shipped else "Paid"
            elif canceled:
                state = "Canceled"
            yield raw, (case, result, state, str(3 - credit if paid else 0), str(version))


def verify(kova):
    inputs = fixture("input.csv")
    expectations = fixture("expected.csv")
    if len(inputs) != len(expectations):
        raise AssertionError(f"{len(inputs)} input rows but {len(expectations)} expected rows")
    rows = list(zip(inputs, expectations))
    rows.extend(enumerate_traces())
    program = [(HERE / "order.kova").read_text(), (HERE / "ledger.kova.in").read_text(),
               """@io
pub fn main() -> i64 {
    let total = money(3, Currency.USD) catch { return 1 }
    let initial = open_order(OrderId { value: 11 }, UserId { value: 22 }, total)
    let mut order = initial"""]
    previous = None
    for (case, oid, uid, version, action, units, currency), expected in rows:
        assert case == expected[0] and action in ("Pay", "Ship", "Cancel", "Refund")
        if case != previous:
            program.append("    order = initial")
            previous = case
        program.append(f'    order = step(order, {oid}, {uid}, {version}, "{action}", '
                       f'{units or 0}, Currency.{currency or "USD"})')
    program.append("    return 0\n}")
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "main.kova"
        source.write_text(program[0] + """
fn swapped(id: OrderId, user: UserId, total: Money) -> Order {
    return open_order(user, id, total)
}
""")
        check = subprocess.run([kova, "check", source], capture_output=True, text=True)
        diagnostic = check.stdout + check.stderr
        if not check.returncode or not all(token in diagnostic for token in
                                            ("E0202", "open_order", "OrderId", "UserId")):
            raise AssertionError(f"expected swapped ID type error, got {diagnostic}")
        binary = source.with_suffix("")
        source.write_text("\n".join(program))
        subprocess.run([kova, "build", source, "--opt=0", "-o", binary], check=True)
        output = subprocess.check_output([binary], text=True).splitlines()
    if len(rows) != len(output):
        raise AssertionError(f"expected {len(rows)} ledger entries, got {len(output)}")
    for (raw, expected), actual in zip(rows, output):
        if actual != ",".join(expected[1:]):
            raise AssertionError((raw, expected, actual))
    print(f"{len(rows)} ledger entries passed, including 125 length-three traces")


if __name__ == "__main__":
    verify(sys.argv[1])
