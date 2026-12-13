import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import torch
from torch._dynamo.exc import Unsupported

from audio8_api import Audio8Engine, GenerationStopped
from audio8_optimization import Audio8Optimization, CompilationUnavailable


class TinyModel:
    device = torch.device('cpu')
    dtype = torch.float32
    config = SimpleNamespace(num_codebooks=2, max_seq_len=8)
    fast_freqs_cis = torch.arange(4).reshape(2, 2)
    fast_norm = fast_output = staticmethod(lambda value: value)

    def __init__(self):
        self.layers = [SimpleNamespace(attention=SimpleNamespace())]
        self.fast_layers = []
        self.setup_calls = 0
        self.generate = Mock()
        self.slow_calls = []
        self.output = torch.zeros((1, 2))

    def _causal_mask(self, mask, position, count):
        return torch.arange(count)[None, :] <= position[:, None]

    def _setup_generation_caches(self, batch_size, max_length, dtype):
        self.setup_calls += 1
        self.layers[0].attention.kv_cache = SimpleNamespace(
            keys=torch.zeros((batch_size, max_length), dtype=dtype),
            values=torch.zeros((batch_size, max_length), dtype=dtype))

    def _fast_step(self, hidden, position):
        return hidden[:, -1]

    def _processed_scores(self, *args):
        raise AssertionError('unprepared scorer')

    def _generate_codebooks(self, value):
        self.output.fill_(value)
        return self.output

    def _slow_step(self, ids, position, positions, mask):
        self.slow_calls.append((ids.shape[-1], mask.shape[-1]))
        return self.output, self.output


class OptimizationTests(unittest.TestCase):
    def optimized(self):
        model = TinyModel()
        with patch.object(torch, 'compile', side_effect=lambda fn, **_kwargs: fn):
            optimizer = Audio8Optimization(torch, model)
        return model, optimizer

    def test_constructor_only_prepares_storage_without_synthesis(self):
        model, _ = self.optimized()
        self.assertEqual(model.setup_calls, 1)
        model.generate.assert_not_called()
        self.assertEqual(model.slow_calls, [])

    def test_request_caches_reuse_addresses_but_clear_previous_utterance(self):
        model, _ = self.optimized()
        cache = model.layers[0].attention.kv_cache
        address = cache.keys.data_ptr()
        cache.keys.fill_(7); cache.values.fill_(9)
        model._setup_generation_caches(1, 6, model.dtype)
        self.assertEqual(cache.keys.data_ptr(), address)
        self.assertEqual(cache.keys.count_nonzero().item(), 0)
        self.assertEqual(cache.values.count_nonzero().item(), 0)

    def test_retained_frame_is_not_overwritten_by_next_graph_execution(self):
        model, _ = self.optimized()
        first = model._generate_codebooks(1)
        model._generate_codebooks(2)
        self.assertTrue(torch.equal(first, torch.ones_like(first)))

    def test_prefill_is_eager_and_decode_mask_is_padded_without_aliasing_output(self):
        model, _ = self.optimized()
        ids = torch.zeros((1, 3, 2), dtype=torch.long)
        model._slow_step(ids, None, None, torch.ones((1, 2)))
        result = model._slow_step(ids[:, :, :1], None, None, torch.ones((1, 3)))
        model.output.fill_(4)
        self.assertEqual(model.slow_calls, [(2, 2), (1, 8)])
        self.assertEqual(result[0].count_nonzero().item(), 0)

    def test_compiler_failure_can_return_to_prepared_execution(self):
        model, optimizer = self.optimized()
        optimizer._compiled_fast = Mock(side_effect=Unsupported('test compiler failure'))
        with self.assertRaises(CompilationUnavailable): model._generate_codebooks(1)
        optimizer.disable_compile()
        self.assertEqual(optimizer.mode, 'prepared')
        self.assertTrue(torch.equal(model._generate_codebooks(3), torch.full((1, 2), 3.0)))
        model._setup_generation_caches(1, 6, model.dtype)
        self.assertEqual(model.setup_calls, 2)

    def test_device_error_is_not_retried_as_a_compile_failure(self):
        model, optimizer = self.optimized()
        optimizer._compiled_fast = Mock(side_effect=RuntimeError('HIP error: illegal memory access'))
        with self.assertRaisesRegex(RuntimeError, 'HIP error'): model._generate_codebooks(1)

    def test_compiler_constructor_failure_preserves_working_prepared_path(self):
        model = TinyModel()
        with patch.object(torch, 'compile', side_effect=Unsupported('test compiler failure')):
            optimizer = Audio8Optimization(torch, model)
        self.assertEqual(optimizer.mode, 'prepared')
        model.generate.assert_not_called()

    def test_legacy_execution_is_available_without_preparation(self):
        model = TinyModel()
        original = model._fast_step
        with patch.object(torch, 'compile') as compile:
            Audio8Optimization(torch, model, 'eager')
        self.assertEqual(model._fast_step, original)
        compile.assert_not_called()
        self.assertEqual(model.setup_calls, 0)


class RetryTests(unittest.TestCase):
    def engine(self):
        engine = Audio8Engine.__new__(Audio8Engine)
        engine.optimization = SimpleNamespace(disable_compile=Mock())
        engine.model = SimpleNamespace(generate=Mock(side_effect=[CompilationUnavailable(), 'complete']))
        engine.torch = SimpleNamespace(manual_seed=Mock(), cuda=SimpleNamespace(manual_seed_all=Mock()))
        return engine

    def test_retry_preserves_custom_reference_and_sampling_and_resets_seed(self):
        engine = self.engine()
        reference = object(); criteria = object()
        self.assertEqual(engine._generate_codes({'reference_codes': reference}, criteria,
                         threading.Event(), time.monotonic()+5), 'complete')
        first, second = engine.model.generate.call_args_list
        self.assertEqual(first, second)
        self.assertIs(second.kwargs['reference_codes'], reference)
        self.assertIs(second.kwargs['stopping_criteria'], criteria)
        engine.torch.manual_seed.assert_called_once_with(42)
        engine.torch.cuda.manual_seed_all.assert_called_once_with(42)

    def test_cancelled_or_expired_attempt_never_retries_synthesis(self):
        for cancelled in [False, True]:
            engine = self.engine(); cancel = threading.Event()
            if cancelled: cancel.set()
            deadline = time.monotonic() + (5 if cancelled else -1)
            with self.assertRaises(GenerationStopped): engine._generate_codes({}, [], cancel, deadline)
            self.assertEqual(engine.model.generate.call_count, 1)


if __name__ == '__main__': unittest.main()
