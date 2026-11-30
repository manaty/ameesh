# SPDX-License-Identifier: AGPL-3.0-only
import json
import unittest

from ameesh.relay import ResponsesUsageMeter, settle


class ResponsesUsageTests(unittest.TestCase):
    def test_completed_stream_separates_cached_input(self):
        meter = ResponsesUsageMeter("requested")
        event = {"type": "response.completed", "response": {
            "model": "actual", "usage": {"input_tokens": 120,
                "input_tokens_details": {"cached_tokens": 80}, "output_tokens": 12}}}
        meter.sse_line(b"data: " + json.dumps(event).encode())
        usage = meter.usage
        self.assertEqual((usage.model, usage.input_tokens, usage.cache_read_tokens,
                          usage.output_tokens), ("actual", 40, 80, 12))
        self.assertTrue(usage.started and usage.complete)

    def test_buffered_response_and_cache_cannot_exceed_input(self):
        meter = ResponsesUsageMeter("requested")
        meter.body(b'{"usage":{"input_tokens":10,"input_tokens_details":{"cached_tokens":20},"output_tokens":0}}')
        self.assertEqual((meter.usage.input_tokens, meter.usage.cache_read_tokens), (0, 10))
        self.assertTrue(meter.usage.complete)

    def test_disconnected_stream_keeps_conservative_settlement(self):
        meter = ResponsesUsageMeter("requested")
        meter.event({"type": "response.output_text.delta", "delta": "hello"})
        usage = settle(meter.usage, 300, 1000)
        self.assertEqual((usage.input_tokens, usage.output_tokens), (100, 1000))
        self.assertEqual(usage.produced_chars, 5)


if __name__ == "__main__":
    unittest.main()
