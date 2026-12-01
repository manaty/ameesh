import json
import unittest

from ameesh.relay import ResponsesUsageMeter, settle


class ResponsesMeterTest(unittest.TestCase):
    def test_completed_stream_records_uncached_and_cached_input(self):
        meter = ResponsesUsageMeter('requested')
        event = {'type': 'response.completed', 'response': {'model': 'served', 'usage': {
            'input_tokens': 100, 'input_tokens_details': {'cached_tokens': 40},
            'output_tokens': 12}}}
        line = b'data: ' + json.dumps(event).encode() + b'\n'
        meter.sse_line(line)
        meter.sse_line(line)
        usage = settle(meter.usage, 300, 1000)
        self.assertEqual((usage.model, usage.input_tokens, usage.cache_read_tokens,
                          usage.output_tokens), ('served', 60, 40, 12))
        self.assertTrue(usage.complete)

    def test_incomplete_stream_preserves_conservative_settlement(self):
        meter = ResponsesUsageMeter('requested')
        meter.sse_line(b'data: {"type":"response.created"}\n')
        usage = settle(meter.usage, 300, 1000)
        self.assertEqual((usage.input_tokens, usage.output_tokens), (100, 1000))

    def test_invalid_cached_count_does_not_reduce_billable_input(self):
        for cached in (101, -1, True, '40'):
            with self.subTest(cached=cached):
                meter = ResponsesUsageMeter('requested')
                meter.body(json.dumps({'usage': {'input_tokens': 100,
                    'input_tokens_details': {'cached_tokens': cached},
                    'output_tokens': 12}}).encode())
                usage = settle(meter.usage, 300, 1000)
                self.assertEqual((usage.input_tokens, usage.cache_read_tokens), (100, 0))
