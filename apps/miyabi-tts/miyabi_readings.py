"""Pronunciation mapping for complete Miyabi phrases. No model or training dependencies."""
from __future__ import annotations

import re
from functools import lru_cache

SEPARATOR = re.compile(r"[ \t-]+")
SPELLINGS = {"aluminum": "aluminium", "cesium": "caesium", "sulphur": "sulfur"}


@lru_cache(maxsize=4)
def _matcher(terms):
    # Try whole phrases first. Do not give words such as "of" a global reading.
    phrases, japanese = [], []
    for key in sorted(terms, key=len, reverse=True):
        if key.isascii():
            phrases.append(SEPARATOR.pattern.join(map(re.escape, key.split())))
        else:
            japanese.append(re.escape(key))
    english = r"\b(?:" + "|".join([*phrases, "[a-z]+"]) + r")\b"
    return re.compile("|".join([english, *japanese]), re.ASCII | re.IGNORECASE)


def render_names(text, names):
    """Pass a kana map for the teacher, or the exported map for its matching model."""
    def replace(match):
        key = SEPARATOR.sub(" ", match[0].lower())
        return names.get(SPELLINGS.get(key, key), match[0])

    matcher = _matcher(tuple(k for k in names if " " in k or not k.isascii()))
    return matcher.sub(replace, text)


# Match symbols only when explicitly identified. He, In and No also occur in
# ordinary sentences. Keep the caller's cue and never expand parts of H2O.
SYMBOL = re.compile(r"(元素記号(?:の|は|が|[：:])?[ \t　]*)([A-Z][a-z]?)\b", re.ASCII)
PRIVATE = re.compile("[\ue100-\ue5ff]")

# Only these complete short utterances were selected with four steps.
# All other contexts retain the voice's existing settings.
SHORT_SEEDS = {
    "lady": {"hydrogen": 43, "mythos": 81, "opus": 43, "dense": 43, "transformer": 7,
             "mixture of experts": 7},
    "dandy": {"anthropic": 42, "sonnet": 43, "haiku": 42, "mixture of experts": 82,
              "flashattention": 7, "reinforcement": 7, "reinforcement learning": 7},
    "maid": {"anthropic": 43, "google": 42, "opus": 7, "haiku": 73, "astra": 43, "luna": 42,
             "mixture of experts": 7},
}
ISOLATED_SEEDS = {"dandy": {"mixture of experts": 42}, "maid": {"mixture of experts": 7, "hydrogen": 43}}
ALIASES = {"anthoropic": "anthropic", "mixture of expart": "mixture of experts",
           "mixture of expert": "mixture of experts"}
# The kana reference was clearer than the learned rows for these isolated terms.
ISOLATED_KANA = {"rlhf": "アールエルエイチエフ", "temperature": "テンパラチャー",
                 "vision transformer": "ビジョントランスフォーマー"}


def short_seed(text, voice):
    phrase = text.removesuffix("。")
    seeds = SHORT_SEEDS if phrase.endswith("です") else ISOLATED_SEEDS
    key = SEPARATOR.sub(" ", phrase.removesuffix("です").lower())
    return seeds.get(voice, {}).get(ALIASES.get(key, key))


def learned_text(phrase, mapping):
    """Translate to the pinned checkpoint's private tokens only at the worker boundary."""
    phrase = PRIVATE.sub("�", phrase)
    suffix = "。" if phrase.endswith("。") else ""
    isolated = SEPARATOR.sub(" ", phrase.removesuffix("。").lower())
    if isolated in ISOLATED_KANA:
        return ISOLATED_KANA[isolated] + suffix

    def symbol(match):
        return match[1] + mapping["symbols"].get(match[2], match[2])

    return render_names(SYMBOL.sub(symbol, phrase), mapping["names"])
