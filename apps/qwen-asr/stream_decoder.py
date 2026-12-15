"""One FP32 Qwen instance. Text proposals are verified by its greedy decoder."""
import hashlib
import json
from pathlib import Path

import numpy as np
import onnxruntime as ort
import torch


def repeating_draft(ids):
    return any(ids[-n:] * 4 == ids[-4*n:] for n in range(1, min(5, len(ids)//4) + 1))


class Detector:
    def __init__(self, session):
        self.session = session
        self.context = np.zeros(64, dtype=np.float32)
        self.state = np.zeros((2, 1, 128), dtype=np.float32)

    def voiced(self, samples):
        block = np.concatenate((self.context, samples))
        prob, self.state = self.session.run(None, {
            "input": block[None], "sr": np.array(16000, dtype=np.int64), "state": self.state,
        })
        self.context = samples[-64:].copy()
        return prob.item() >= .5


class JapaneseDecoder:
    def __init__(self, backend, assets: Path):
        self.net = backend.model.eval().thinker
        if any(p.dtype != torch.float32 for p in self.net.parameters()):
            raise ValueError("Japanese streaming requires FP32")
        self.processor = backend.processor
        self.prompt = backend._build_text_prompt("", "Japanese")
        self.device = backend.model.device
        table = json.loads((assets / "suggestions.json").read_text())
        self.suggestions = {tuple(item[:-1]): item[-1] for item in table}
        vad = (assets / "silero.onnx").read_bytes()
        if hashlib.sha256(vad).hexdigest() != "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3":
            raise ValueError("Unexpected VAD")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(vad, opts, providers=["CPUExecutionProvider"])

    def detector(self):
        return Detector(self.session)

    @torch.inference_mode()
    def warmup(self, seconds):
        # Qwen batches full one-second windows, padding the last one. MIOpen
        # searches for a separate convolution algorithm for each batch size.
        # Run this under the service account before accepting the first turn.
        tower = self.net.audio_tower
        for batch in range(1, min(seconds, tower.conv_chunksize) + 1):
            x = torch.zeros((batch, 1, tower.num_mel_bins, 2*tower.n_window),
                            dtype=torch.float32, device=self.device)
            for conv in (tower.conv2d1, tower.conv2d2, tower.conv2d3):
                x = torch.nn.functional.gelu(conv(x))
        _, scores, kv = self.prefill(np.zeros(32000, dtype=np.float32), [], 0)
        for width in (1, 2, 3):
            tokens = scores[:, -1:].argmax(-1).repeat(1, width)
            out = self.net.model(input_ids=tokens, past_key_values=kv, use_cache=True)
            scores, kv = self.net.lm_head(out.last_hidden_state), out.past_key_values
        torch.cuda.synchronize(self.device)

    def text(self, ids):
        return self.processor.tokenizer.decode(ids, skip_special_tokens=True,
                                               clean_up_tokenization_spaces=False)

    def suggest(self, ids):
        tail = ids[-4:]
        proposed = []
        for _ in range(2):
            for n in range(min(len(tail), 4), 0, -1):
                value = self.suggestions.get(tuple(tail[-n:]))
                if value is not None:
                    proposed.append(value)
                    tail.append(value)
                    break
            else:
                break
        return proposed

    def prefill(self, pcm, previous, check):
        data = self.processor(text=[self.prompt], audio=[pcm], return_tensors="pt", padding=True)
        data = data.to(self.device).to(torch.float32)
        tokens = data.input_ids
        prompt = tokens.size(1)
        if previous:
            tokens = torch.cat([tokens, tokens.new_tensor([previous])], -1)
        audio = self.net.get_audio_features(data.input_features, data.feature_attention_mask)
        embeds = self.net.get_input_embeddings()(tokens)
        x = embeds.masked_scatter((tokens == self.net.config.audio_token_id).unsqueeze(-1), audio)
        out = self.net.model(inputs_embeds=x, use_cache=True)
        return prompt, self.net.lm_head(out.last_hidden_state[:, -check-1:]), out.past_key_values

    @torch.inference_mode()
    def decode(self, pcm, previous, rollback, correction, stop, progress):
        # Recompute acoustic states for this snapshot. Only the token prefix
        # crosses snapshots, never the KV cache of a different waveform.
        budget = 192
        previous = previous[:budget-1]
        ids = previous[:max(0, len(previous)-rollback)]
        while ids and "\ufffd" in self.text(ids):
            ids.pop()
        draft = previous[len(ids):]
        proposal = draft
        prompt, scores, kv = self.prefill(pcm, previous, len(draft))
        pos = 0
        speculative = False
        while len(ids) < budget:
            choices = scores.reshape(-1, scores.size(-1)).argmax(-1).tolist()
            accepted = 0
            for wanted, got in zip(proposal, choices):
                if wanted != got:
                    break
                accepted += 1
            ids.extend(proposal[:accepted])
            if not speculative:
                pos += accepted
            if accepted < len(proposal):
                kv.crop(prompt+len(ids))
            token = choices[accepted]
            if token in (151643, 151645):
                return ids, self.text(ids), True
            ids.append(token)
            if correction:
                progress(self.text(ids))
            elif repeating_draft(ids) or len(ids) >= budget:
                # Discard only this provisional update. The next decode keeps
                # all of the audio and the previous non-repeating draft.
                return None
            if stop.is_set() or len(ids) >= budget:
                break
            proposal = []
            speculative = False
            if correction:
                # Resume at a matching token after a short substitution. The
                # suggested suffix is still checked at every position.
                for j in range(pos, min(pos+12, len(draft))):
                    if draft[j] == token:
                        pos = j+1
                        proposal = draft[pos:]
                        break
                if not proposal:
                    proposal = self.suggest(ids)
                    speculative = True
                proposal = proposal[:budget-len(ids)-1]
            tail = torch.tensor([[token, *proposal]], device=self.device)
            out = self.net.model(input_ids=tail, past_key_values=kv, use_cache=True)
            kv = out.past_key_values
            scores = self.net.lm_head(out.last_hidden_state)
        return ids, self.text(ids), False
