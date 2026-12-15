"""Short text-only draft proposals from training sentences, never force tokens."""
from collections import Counter, defaultdict

from fleurs_data import references


class Continuations:
    def __init__(self, sequences, order=4, max_tokens=2, min_count=2, min_share=.35):
        counts = defaultdict(Counter)
        for seq in sequences:
            for i, token in enumerate(seq):
                for k in range(1, min(order, i)+1):
                    counts[tuple(seq[i-k:i])][token] += 1
        self.best = {}
        self.order = order
        self.max_tokens = max_tokens
        for ctx, counter in counts.items():
            token, n = counter.most_common(1)[0]
            if n >= min_count and n >= min_share*sum(counter.values()):
                self.best[ctx] = token

    def __call__(self, ids):
        history = list(ids[-self.order:])
        proposal = []
        for _ in range(self.max_tokens):
            for k in range(min(self.order, len(history)), 0, -1):
                token = self.best.get(tuple(history[-k:]))
                if token is not None:
                    proposal.append(token)
                    history.append(token)
                    break
            else:
                break
        return proposal


def training_continuations(data, tokenizer):
    texts = sorted(set(references(data, "train").values()))
    return Continuations(tokenizer.encode(s, add_special_tokens=False) for s in texts)
