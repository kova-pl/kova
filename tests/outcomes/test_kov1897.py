import unittest

from operations import CommitError, Err, Ok, Progress, ShortWrite, Sink, receipt


class Outcomes(unittest.TestCase):
    def test_partial_timeout(self):
        sink = Sink()
        data = b"abcdefghij"
        result = sink.write_progress(data)
        self.assertEqual(result, Err(Progress(ShortWrite.TIMED_OUT, 8, "bytes")))
        self.assertEqual(sink.buffer, data[:8])

        legacy = Sink()
        old_result = legacy.write_all(data)
        self.assertEqual(old_result, Err(ShortWrite.TIMED_OUT))
        self.assertIsNone(getattr(old_result.error, "accepted", None))
        self.assertEqual(legacy.buffer, data[:8])
        self.assertEqual(Sink().write_all(data[:4]), Ok(None))

    def test_commit_evidence(self):
        self.assertEqual(receipt(b"rejected"), Err(CommitError.REJECTED))
        self.assertEqual(receipt(b"aborted"), Err(CommitError.UNCOMMITTED))
        self.assertEqual(receipt(b"committed"), Ok(None))
        self.assertEqual(receipt(b""), Err(CommitError.UNKNOWN))


if __name__ == "__main__":
    unittest.main()
