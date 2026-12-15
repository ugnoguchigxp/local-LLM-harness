"""CTC latency objectives for controlled fine-tuning experiments.

Small PyTorch reference implementation for matched fine-tuning experiments.
The recurrence works on the blank-interleaved transcript, without a k2 dependency.
"""
import torch
import torch.nn.functional as F


def peak_first(logits, frames, temperature=10.0):
    """Tian et al., Peak-First CTC, Eqs. 3-5. Per-utterance sum over valid pairs."""
    logp = (logits / temperature).log_softmax(-1)
    # Only the earlier prediction learns. The next frame is a training target.
    teacher = logp[:, 1:].detach()
    kl = F.kl_div(logp[:, :-1], teacher, log_target=True, reduction="none").sum(-1)
    valid = torch.arange(1, logits.size(1), device=logits.device) < frames[:, None]
    return kl.masked_fill(~valid, 0).sum(1)


def delay_ctc(logits, targets, frames, lengths, penalty=0.0):
    """Yao et al., Eq. 9. Return unreduced losses for B,T,C logits and B,U labels (blank 0)."""
    batch, steps, classes = logits.shape
    if logits.dtype not in (torch.float32, torch.float64):
        raise ValueError("Use float32 or float64 for the CTC recurrence")
    if targets.ndim != 2 or targets.shape[0] != batch or frames.shape != (batch,) or lengths.shape != (batch,):
        raise ValueError("Inconsistent batch dimensions")
    if ((lengths < 0) | (lengths > targets.shape[1]) | (frames < 1) | (frames > steps)).any():
        raise ValueError("Lengths out of bounds")
    valid = torch.arange(targets.shape[1], device=targets.device) < lengths[:, None]
    if (((targets < 1) | (targets >= classes)) & valid).any():
        raise ValueError("Invalid label or blank in target")
    repeats = ((targets[:, 1:] == targets[:, :-1]) & valid[:, 1:]).sum(1)
    if (lengths + repeats > frames).any():
        raise ValueError("No valid CTC path")

    labels = targets.new_zeros(batch, 2 * targets.shape[1] + 1)
    labels[:, 1::2] = targets.masked_fill(~valid, 0)
    token = labels.ne(0)
    # A two-state jump must enter a different non-blank symbol.
    skip = token & (labels != F.pad(labels, (2, 0))[:, :-2])
    emissions = logits.log_softmax(-1).gather(2, labels[:, None].expand(-1, steps, -1))
    # A finite sentinel avoids undefined derivatives of logaddexp(-inf, -inf).
    unreachable = -1e30
    alpha = logits.new_full(labels.shape, unreachable)
    alpha[:, 0] = 0
    center = (frames[:, None].to(logits.dtype) - 1) / 2
    for t in range(steps):
        prev = F.pad(alpha, (2, 0), value=unreachable)
        enter = torch.logaddexp(prev[:, 1:-1], prev[:, :-2].masked_fill(~skip, unreachable))
        # Pay once on entry to each label. Staying on that label or entering blank is free.
        enter = enter + token * (penalty * (center - t))
        nxt = torch.logaddexp(alpha, enter) + emissions[:, t]
        alpha = torch.where(t < frames[:, None], nxt, alpha)
    final = 2 * lengths[:, None]
    blank = alpha.gather(1, final)
    last = alpha.gather(1, (final - 1).clamp_min(0)).masked_fill(final == 0, unreachable)
    return -torch.logaddexp(blank, last).squeeze(1)
