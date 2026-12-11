#!/usr/bin/env python3
"""Reconcile private listing pages with review decisions. No network or state writes."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys


def require(test, message):
    if not test:
        raise ValueError(message)


def label(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def labels(values):
    return isinstance(values, list) and all(label(value) for value in values)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate JSON field')
        result[key] = value
    return result


def reconcile(data):
    """Check declared boundaries only. Never infer depth or authority from coverage."""
    require(isinstance(data, dict) and type(data.get('schema_version')) is int
            and data['schema_version'] == 1, 'expected schema version 1')
    expected = data['expected_sources']
    require(labels(expected) and expected and len(expected) == len(set(expected)),
            'expected_sources must be nonempty and unique')
    sources = data['sources']
    require(isinstance(sources, dict) and set(sources) <= set(expected), 'unexpected source')
    inventory, gaps = set(), {}
    occurrences = pages = 0
    for name in expected:
        if name not in sources:
            gaps[name] = 'unobserved'
            continue
        source = sources[name]
        require(isinstance(source, dict) and isinstance(source['pages'], list), 'invalid source')
        cursor = None
        seen = set()
        for index, page in enumerate(source['pages']):
            require(isinstance(page, dict) and page['cursor'] == cursor
                    and (not index or cursor is not None), 'broken page chain')
            require(labels(page['ids']), 'invalid page IDs')
            seen.add(cursor)
            cursor = page['next']
            require(type(page['more']) is bool and
                    (label(cursor) if page['more'] else cursor is None),
                    'missing or contradictory page end')
            require(cursor is None or cursor not in seen, 'cursor cycle')
            occurrences += len(page['ids'])
            pages += 1
            inventory.update(page['ids'])
        if 'gap' in source:
            require(label(source['gap']), 'empty source gap')
            gaps[name] = source['gap']
        elif not source['pages'] or cursor is not None:
            gaps[name] = 'unobserved' if not source['pages'] else 'more pages'
    rows, stages, decisions, unread, uncertain = set(), Counter(), Counter(), [], []
    require(isinstance(data['items'], list), 'invalid items')
    for row in data['items']:
        require(isinstance(row, dict), 'invalid row')
        key = row['id']
        require(label(key) and key in inventory and key not in rows, 'unknown or repeated item')
        rows.add(key)
        stage, decision = row['stage'], row['decision']
        require(stage in ('listed', 'blocked', 'partial', 'inspected'), 'invalid stage')
        require(decision in ('uncertain', 'no_change', 'candidate'), 'invalid decision')
        require(label(row['reason']) and labels(row['evidence']) and labels(row['unread']),
                'reason and explicit evidence/unread arrays required')
        if stage in ('partial', 'inspected'):
            require(row['evidence'], 'content review requires evidence pointers')
        else:
            require(not row['evidence'], 'listing or block is not content evidence')
        if stage != 'inspected':
            require(row['unread'] and decision == 'uncertain', 'open scope needs a hold and gap')
            unread.append(key)
        else:
            require(not row['unread'], 'inspected item has open scope')
        if decision == 'uncertain':
            uncertain.append(key)
        decisions[decision] += 1
        stages[stage] += 1
    missing = sorted(inventory - rows)
    return dict(unique=len(inventory), pages=pages, duplicate_sightings=occurrences-len(inventory),
                stages=dict(stages), decisions=dict(decisions), unaccounted=missing,
                source_gaps=gaps, unread=sorted(unread), uncertain=sorted(uncertain),
                all_listed_inspected=bool(inventory) and not (missing or unread or gaps),
                scope='Declared pages and review boundaries only. Depth and current authority require separate review.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ledger', type=Path)
    args = parser.parse_args()
    try:
        with args.ledger.open(encoding='utf-8') as stream:
            report = reconcile(json.load(stream, object_pairs_hook=unique_keys))
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as exc:
        print('Invalid coverage ledger: ' + str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report['all_listed_inspected'] else 3


if __name__ == '__main__':
    sys.exit(main())
