"""Keep raw decisions alongside majority and hysteresis; null remains abstention."""
from collections import Counter, deque


class Smoother:
    def __init__(self, window=5, threshold=0.7, confirmations=3, dwell_seconds=0.6):
        if window < 1 or confirmations < 1 or not 0 <= threshold <= 1 or dwell_seconds < 0:
            raise ValueError('invalid smoothing parameters')
        self.history = deque(maxlen=window)
        self.threshold, self.confirmations, self.dwell = threshold, confirmations, dwell_seconds
        self.state = self.candidate = None
        self.count, self.since = 0, 0

    def update(self, value, probability, timestamp):
        self.history.append(value)
        counts = Counter(self.history)
        # Retain null votes and avoid an arbitrary winner on ties.
        ordered = counts.most_common()
        majority = ordered[0][0] if len(ordered) == 1 or ordered[0][1] > ordered[1][1] else None
        gated = value if value is not None and probability is not None and probability >= self.threshold else None
        if gated != self.candidate:
            self.candidate, self.count, self.since = gated, 1, timestamp
        else:
            self.count += 1
        if self.count >= self.confirmations and timestamp - self.since >= self.dwell:
            self.state = self.candidate
        return {'raw': value, 'majority': majority, 'threshold': gated, 'hysteresis': self.state}


def sequence_metrics(rows, segments):
    """Score captured frames and measure delays against known source boundaries."""
    def expected_at(seconds):
        return next((s['expected'] for s in segments if s['start_seconds'] <= seconds < s['end_seconds']), None)
    result = {}
    for mode in ['raw', 'majority', 'threshold', 'hysteresis']:
        correct = sum(row['states'][mode] == expected_at(row['media_seconds']) for row in rows)
        abstentions = sum(row['states'][mode] is None for row in rows)
        transitions = []
        for segment in segments:
            start, end, expected = segment['start_seconds'], segment['end_seconds'], segment['expected']
            previous = [r for r in rows if r['completed_seconds'] < start]
            preexisting = bool(previous and previous[-1]['states'][mode] == expected)
            matched = next((r for r in rows if start <= r['media_seconds'] < end
                           and r['states'][mode] == expected), None)
            transitions.append({'expected': expected, 'source_start_seconds': start,
                                'state_already_present_before_transition': preexisting,
                                'response_delay_seconds': matched['completed_seconds'] - start
                                    if matched is not None and not preexisting else None})
        realtime = [r for r in rows if expected_at(r['completed_seconds']) is not None]
        result[mode] = {'n': len(rows), 'correct': correct, 'abstentions': abstentions,
                       'wrong': len(rows)-correct-abstentions,
                       'state_changes': sum(a['states'][mode] != b['states'][mode] for a,b in zip(rows, rows[1:])),
                       'realtime_n': len(realtime),
                       'realtime_correct': sum(r['states'][mode] == expected_at(r['completed_seconds']) for r in realtime),
                       'transitions': transitions}
    return result
