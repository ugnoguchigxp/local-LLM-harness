"""Single-request execution optimization for the checksum-pinned Audio8 model.

Weights, reference voices, sampling parameters and the waveform codec are untouched.
Only the two AR execution paths are prepared/compiled; generation and its stopping
criteria remain in the original model implementation.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class CompilationUnavailable(Exception):
    """The compiler failed before a complete utterance could be returned."""


class Audio8Optimization:
    def __init__(self, torch, model, mode: str = "compiled"):
        if mode not in ("eager", "prepared", "compiled"):
            raise ValueError("AUDIO8_INFERENCE_MODE must be eager, prepared or compiled")
        self.torch, self.model, self.mode = torch, model, mode
        self._compiled_fast = self._compiled_slow = None
        if mode == "eager":
            return
        self._prepare_fast_head()
        if mode == "compiled":
            self._enable_compile()

    def _prepare_fast_head(self):
        torch, model = self.torch, self.model
        count = model.config.num_codebooks
        positions = [torch.tensor([p], device=model.device, dtype=torch.long) for p in range(count)]
        mask = torch.ones((1, count), device=model.device, dtype=torch.bool)
        ropes = [model.fast_freqs_cis[p] for p in positions]
        masks = [model._causal_mask(mask, p, count) for p in positions]

        def fast_step(hidden, position):
            for layer in model.fast_layers:
                hidden = layer(hidden, ropes[position], masks[position], positions[position])
            return model.fast_output(model.fast_norm(hidden))[:, -1]

        def processed_scores(input_ids, scores, processors, top_k, top_p, temperature):
            scores = processors(input_ids, scores)
            # Preserve the pinned model's top-p-before-top-k filtering and RNG use.
            sorted_scores, sorted_indices = torch.sort(scores, descending=True, dim=-1)
            cumulative = torch.cumsum(torch.softmax(sorted_scores, dim=-1), dim=-1)
            indices = torch.arange(sorted_scores.shape[-1], device=scores.device)
            threshold = torch.full((), top_p, dtype=cumulative.dtype, device=cumulative.device)
            remove = (cumulative > threshold) | (indices >= top_k)
            remove[..., 0] = False
            remove = torch.zeros_like(remove).scatter(1, sorted_indices, remove)
            scores = scores.masked_fill(remove, float("-inf"))
            value = torch.full((), temperature, dtype=scores.dtype, device=scores.device).clamp_min(1e-5)
            return scores / value

        model._fast_step = fast_step
        model._processed_scores = processed_scores

    def _enable_compile(self):
        torch, model = self.torch, self.model
        from torch._dynamo.exc import TorchDynamoException

        self._compiler_error = TorchDynamoException
        self._original_fast = model._generate_codebooks
        self._original_slow = model._slow_step
        self._original_setup = model._setup_generation_caches
        # Graphs retain cache pointers. Allocate once, then clear for every request.
        # This prepares storage without generating tokens or synthesizing audio.
        model._setup_generation_caches(1, model.config.max_seq_len, model.dtype)

        def setup(batch_size, max_length, dtype):
            if batch_size != 1 or dtype != model.dtype:
                raise ValueError("Audio8 compiled execution requires a single request in the model dtype")
            for layer in (*model.layers, *model.fast_layers):
                layer.attention.kv_cache.keys.zero_()
                layer.attention.kv_cache.values.zero_()

        model._setup_generation_caches = setup
        try:
            # Equivalent to reduce-overhead, with the original RNG implementation.
            options = {"triton.cudagraphs": True, "fallback_random": True}
            self._compiled_fast = torch.compile(self._original_fast, fullgraph=True, dynamic=False, options=options)
            self._compiled_slow = torch.compile(self._original_slow, fullgraph=True, dynamic=False, options=options)
        except TorchDynamoException:
            self.disable_compile()
            return

        def fast(*args, **kwargs):
            try:
                torch.compiler.cudagraph_mark_step_begin()
                # The caller keeps generated frames; never hand out graph storage.
                return self._compiled_fast(*args, **kwargs).clone()
            except Exception as error:
                self._raise_compile_error(error)

        def slow(ids, cache_position, position_ids, mask):
            if ids.shape[-1] != 1:
                return self._original_slow(ids, cache_position, position_ids, mask)
            try:
                mask = torch.nn.functional.pad(mask, (0, model.config.max_seq_len - mask.shape[-1]))
                result = self._compiled_slow(ids, cache_position, position_ids, mask)
                return tuple(value.clone() for value in result)
            except Exception as error:
                self._raise_compile_error(error)

        model._generate_codebooks = fast
        model._slow_step = slow

    def _raise_compile_error(self, error):
        # Do not retry device faults/OOMs as if they were compiler incompatibility.
        graph_storage_error = isinstance(error, RuntimeError) and "output of CUDAGraphs" in str(error)
        if isinstance(error, self._compiler_error) or graph_storage_error:
            raise CompilationUnavailable() from error
        raise error

    def disable_compile(self):
        model = self.model
        model._generate_codebooks = self._original_fast
        model._slow_step = self._original_slow
        model._setup_generation_caches = self._original_setup
        self._compiled_fast = self._compiled_slow = None
        self.mode = "prepared"
        logger.warning("Audio8 compilation unavailable; continuing with prepared execution")
