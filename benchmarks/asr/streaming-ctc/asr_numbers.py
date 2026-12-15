"""Japanese integer and counter equivalence for scoring, never used in inference."""
import re

from accuracy_report import normalize
from punctuate import DIGITS, UNITS


# Consume the complete unit, including the exponent in km² after NFKC.
ALIASES = {"平方キロメートル": "km2", "平方メートル": "m2", "キロメートル": "km",
           "メートル": "m", "パーセント": "%"}
COUNTERS = set(ALIASES) | set(ALIASES.values()) | set("年月日時分秒人つ匹本枚個台回冊番歳階件名社倍度円点章位世球杯歩")
COUNTERS.update(["週間", "か月", "カ月", "ヶ月", "時間", "世紀", "種類", "連勝", "フィート", "マイル", "ラン"])
SUFFIX = re.compile("|".join(sorted(COUNTERS, key=lambda s: (-len(s), s))))
INTEGER = re.compile(r"[0-9]{1,3}(?:,[0-9]{3})+|[0-9〇零一二三四五六七八九十百千万]+")


def under_man(text):
    if text.isdecimal():
        return text
    total, previous, digit = 0, 10000, ""
    for c in text:
        if c.isdecimal():
            if digit or c == "0":
                return None
            digit = c
        elif c in UNITS and UNITS[c] < previous:
            previous = UNITS[c]
            total += int(digit or 1) * previous
            digit = ""
        else:
            return None
    return str(total + int(digit or 0))


def integer(token):
    text = token.replace(",", "").replace("零", "〇").translate(str.maketrans(DIGITS, "0123456789"))
    head, sep, tail = text.partition("万")
    if not sep:
        return under_man(text)
    a, b = under_man(head), under_man(tail)
    if not a or not b or not (0 < int(a) < 10000 and int(b) < 10000):
        return None
    return str(int(a) * 10000 + int(b))


def quantities(raw):
    """Return canonical spelling plus ordered value/unit pairs, without a reference."""
    text = normalize(raw).replace("ふたり", "二人").replace("ひとり", "一人")
    out, pairs = [], []
    cursor = 0
    for match in INTEGER.finditer(text):
        start, end = match.span()
        if start < cursor:
            continue
        unit = SUFFIX.match(text, end)
        if not any(c.isdecimal() for c in match[0]):
            # Avoid reinterpreting words like 一方, 一部, 十分な and 一時的.
            if not unit and not (text.startswith("対", end) or
                                 (text.startswith("の", end) and any(u in match[0] for u in "十百千万"))):
                continue
            if text.startswith(("一時的", "一人前", "十分な", "十分に", "十分で"), start):
                continue
            if start and text[start-1] in "何数幾":
                continue
        value = integer(match[0])
        if value is None:
            continue
        label = unit[0] if unit else ""
        label = ALIASES.get(label, label)
        pairs.append((value, label))
        out.extend([text[cursor:start], value, label])
        cursor = unit.end() if unit else end
    return "".join(out) + text[cursor:], pairs


def number_status(ref, hyp):
    if not ref:
        return ""
    if [n for n, _ in ref] != [n for n, _ in hyp]:
        return "数値または個数に差"
    return "一致" if ref == hyp else "単位に差"
