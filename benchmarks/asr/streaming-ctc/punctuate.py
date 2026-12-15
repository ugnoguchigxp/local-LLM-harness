"""Restore Japanese stops and commas after completed ReazonSpeech hypotheses."""
import argparse
import json
from pathlib import Path
import random
import re
import unicodedata

import torch
from torch import nn
from torch.nn.utils.rnn import pad_sequence
from safetensors.torch import save_file

from fleurs_data import references


MARKS = ("", "、", "。")
DIGITS = "〇一二三四五六七八九"
UNITS = {"十": 10, "百": 100, "千": 1000}
NUMERAL = re.compile(r"[〇零一二三四五六七八九十百千]+")
COUNTERS = re.compile(r"世紀|週間|か月|カ月|ヶ月|キロ|メートル|パーセント|[年月日時分秒人つ匹本枚個台回冊番歳階件名社倍度円万兆億点章位]")


def format_counts(text):
    """Experimental written style for explicit counters, leaving other words alone."""
    def convert(match):
        token = match[0]
        if not COUNTERS.match(text, match.end()):
            return token
        # Preserve approximate quantities and common non-numeric phrases.
        if match.start() and text[match.start() - 1] in "何数幾":
            return token
        if text.startswith(("一時的", "一人前", "十分な", "十分に", "十分で"), match.start()):
            return token
        seq = token.replace("零", "〇")
        if all(c in DIGITS for c in seq):
            return "".join(str(DIGITS.index(c)) for c in seq)
        total, previous, digit = 0, 10000, None
        for c in seq:
            if c in UNITS:
                if UNITS[c] >= previous:
                    return token
                previous = UNITS[c]
                total += (digit or 1) * previous
                digit = None
            elif digit is not None or c == "〇":
                return token
            else:
                digit = DIGITS.index(c)
        return str(total + (digit or 0))

    return NUMERAL.sub(convert, text)


def example(text):
    chars, labels = [], []
    for c in unicodedata.normalize("NFKC", text):
        if c in MARKS:
            if labels:
                labels[-1] = MARKS.index(c)
        elif not c.isspace():
            chars.append(c)
            labels.append(0)
    return "".join(chars), labels


def add_marks(text, labels):
    """Only insert marks, including when an input has full-width characters."""
    out = []
    i = 0
    for c in text:
        out.append(c)
        if c.isspace():
            continue
        if c in MARKS:
            raise ValueError("Expected unpunctuated ASR output")
        i += len(unicodedata.normalize("NFKC", c))
        out.append(MARKS[labels[i - 1]])
    if i != len(labels):
        raise ValueError("Normalization changed a character boundary")
    return "".join(out)


class Punctuation(nn.Module):
    def __init__(self, size):
        super().__init__()
        self.embed = nn.Embedding(size, 32, padding_idx=0)
        self.context = nn.Conv1d(32, 64, kernel_size=7, padding=3)
        self.output = nn.Linear(64, len(MARKS))

    def forward(self, ids):
        hidden = self.context(self.embed(ids).transpose(1, 2))
        return self.output(torch.relu(hidden.transpose(1, 2)))


def fit(root, seed):
    torch.manual_seed(seed)
    rng = random.Random(seed)
    texts = sorted(set(references(root, "train").values()))
    examples = [example(text) for text in texts]
    vocab = {c: i for i, c in enumerate(sorted(set("".join(x for x, _ in examples))), 2)}

    def encode(chars):
        return torch.tensor([vocab.get(c, 1) for c in chars], dtype=torch.long)

    model = Punctuation(len(vocab) + 2).float()
    data = [(encode(x), torch.tensor(y)) for x, y in examples]
    opt = torch.optim.AdamW(model.parameters(), lr=.003)
    for _ in range(12):
        rng.shuffle(data)
        for j in range(0, len(data), 32):
            inputs, labels = zip(*data[j:j + 32])
            logits = model(pad_sequence(inputs, batch_first=True))
            gold = pad_sequence(labels, batch_first=True, padding_value=-100)
            loss = nn.functional.cross_entropy(logits.flatten(0, 1), gold.flatten())
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()

    @torch.inference_mode()
    def restore(text):
        ids = encode(example(text)[0])
        return add_marks(text, model(ids[None])[0].argmax(-1).tolist()) if len(ids) else text

    save_file(model.state_dict(), root / f"punctuation-{seed}.safetensors",
              metadata={"vocab": json.dumps(vocab)})
    print(len(texts), sum(p.numel() for p in model.parameters()), flush=True)
    model.eval()
    return restore


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("inputs", nargs="+")
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()
    torch.set_num_threads(1)
    torch.use_deterministic_algorithms(True)
    restore = fit(args.root, args.seed)
    for name in args.inputs:
        with (args.root / f"{name}-punct-{args.seed}.jsonl").open("x") as out:
            for line in (args.root / f"{name}.jsonl").read_text().splitlines():
                item = json.loads(line)
                result = dict(name=item["name"], text=restore(item["text"]))
                print(json.dumps(result, ensure_ascii=False), file=out)
