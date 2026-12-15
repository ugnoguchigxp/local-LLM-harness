"""Train a fixed 100-utterance comparison of causal CTC, Delayed-KD and TrimTail."""
import argparse
import json
from pathlib import Path
import random

from safetensors.torch import load_file, save_file
import torch
from torch.nn import functional as F
from torch.nn.utils.rnn import pad_sequence

from kikimimi import load_release
from score import decode, distance
from trial import batch, forward, train


def panels(root):
    rows = json.loads((root / "synthetic.json").read_text())
    seen_text, seen_reading = set(), set()
    unique = []
    for row in sorted(rows, key=lambda r: (r["group"], r["name"])):
        if row["split"] != "train" or row["group"] in seen_text or row["ref"] in seen_reading:
            continue
        seen_text.add(row["group"])
        seen_reading.add(row["ref"])
        unique.append(row)
    if len(unique) < 200:
        raise ValueError("Need 200 distinct prompts")
    return dict(train=unique[:100], held=unique[100:200],
                miyabi=[r for r in rows if r["split"] == "miyabi"],
                fleurs=json.loads((root / "real.json").read_text()))


def full_attention(model):
    # Keep the trained causal convolution kernels in phase. Only the last two
    # attention layers of the offline teacher can attend to the entire clip.
    def unmask(_module, args):
        x, mask, _ = args
        return x, mask, x.size(1)

    for block in model.blocks[-2:]:
        block.attn.register_forward_pre_hook(unmask)


@torch.no_grad()
def check_teacher(model, groups, features, out):
    model.eval()
    posteriors, metrics = {}, {}
    for key in ("train", "held"):
        rows = groups[key]
        edits = correct = first = 0
        for pos in range(0, len(rows), 8):
            chunk = rows[pos:pos + 8]
            x, sizes, mask = batch(chunk, features)
            logp = forward(model, x, mask).log_softmax(-1)
            for row, length, y in zip(chunk, sizes, logp):
                tokens, _ = decode(y[:length].argmax(-1).tolist(), row)
                edits += distance(tokens, row["target"])
                correct += tokens == row["target"]
                first += tokens[:1] == row["target"][:1]
                if key == "train":
                    posteriors[row["name"]] = y[:length].clone()
        metrics[key] = dict(exact=correct, first=first, cer=edits / sum(len(r["target"]) for r in rows))
    save_file(posteriors, out / "teacher.safetensors")
    (out / "quality.json").write_text(json.dumps(metrics, indent=2))
    print(metrics)


def delayed_kl(logits, teacher, sizes, steps):
    """Li et al., Interspeech 2025, Eqs. 1-2. KL(student[t+d] || teacher[t])."""
    student = logits.log_softmax(-1)
    valid = torch.arange(logits.size(1))[None] < sizes[:, None]
    losses = []
    for d in range(steps + 1):
        length = logits.size(1) - d
        if length <= 0:
            break
        loss = F.kl_div(teacher[:, :length].detach(), student[:, d:],
                        log_target=True, reduction="none").sum(-1)
        loss = loss.masked_fill(~valid[:, d:], torch.inf)
        losses.append(F.pad(loss, (0, d), value=torch.inf))
    best = torch.stack(losses).amin(0)
    return best.masked_fill(~valid, 0).sum() / sizes.sum()


def trimmed_frames(rows, targets, lengths, rng, max_ms, keep_ms=0):
    # Causal layers with frozen batch statistics allow exact truncation by
    # shortening the CTC path after computing the common prefix.
    counts = []
    for r, y, n in zip(rows, targets.tolist(), lengths.tolist()):
        # Last 10 ms mel center inside the original audio, plus 320 ms pre-roll.
        mel = 32 + int(round(r["seconds"] * 16000)) // 160 + 1 + keep_ms // 10
        cut = rng.randint(1, max_ms // 10) if max_ms else 0
        minimum = n + sum(a == b for a, b in zip(y[:n], y[1:n]))
        if 2 * cut * 10 >= r["seconds"] * 1000 or (mel - cut + 3) // 4 < minimum:
            cut = 0
        if (mel - cut + 3) // 4 < minimum:
            raise ValueError("Unpadded clip too short for CTC")
        counts.append((mel - cut + 3) // 4)
    return torch.tensor(counts)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--steps", type=int, default=160)
    method = p.add_mutually_exclusive_group()
    method.add_argument("--teacher", action="store_true")
    method.add_argument("--kd-ms", type=int, choices=[0, 40, 80])
    method.add_argument("--trim-ms", type=int, choices=[0, 300, 500])
    method.add_argument("--keep-ms", type=int, choices=[80, 160, 240])
    method.add_argument("--advance-ms", type=int, choices=[40, 80])
    p.add_argument("--weight", type=float, default=1.)
    p.set_defaults(penalty=0., pfr=0.)
    args = p.parse_args()
    torch.set_num_threads(2)
    torch.use_deterministic_algorithms(True)
    groups = panels(args.root)
    features = load_file(args.root / "synthetic.safetensors")
    model = load_release(args.root)
    if args.teacher:
        full_attention(model)
    teacher = None
    if args.kd_ms is not None or args.advance_ms:
        teacher = load_file(args.root / "teacher" / "teacher.safetensors")
        if set(teacher) != {r["name"] for r in groups["train"]}:
            raise ValueError("Teacher and student training splits disagree")
    rng = random.Random(args.seed)

    def objective(logits, targets, sizes, lengths, rows):
        if args.trim_ms is not None or args.keep_ms:
            sizes = trimmed_frames(rows, targets, lengths, rng, args.trim_ms or 0, args.keep_ms or 0)
        loss = F.ctc_loss(logits.log_softmax(-1).transpose(0, 1), targets, sizes, lengths)
        if teacher is not None:
            logp = pad_sequence([teacher[r["name"]] for r in rows], batch_first=True)
            if args.advance_ms:
                # Exploratory control outside the paper. Ask for future teacher
                # predictions now. The student still sees only causal inputs.
                shift = args.advance_ms // 40
                kl = delayed_kl(logits[:, :-shift], logp[:, shift:], sizes - shift, 0)
            else:
                kl = delayed_kl(logits, logp, sizes, args.kd_ms // 40)
            loss = loss + args.weight * kl
        return loss

    args.out.mkdir()
    (args.out / "settings.json").write_text(json.dumps(vars(args), default=str, indent=2))
    train(model, groups["train"], features, args, args.out, objective)
    if args.teacher:
        check_teacher(model, groups, features, args.out)


if __name__ == "__main__":
    main()
