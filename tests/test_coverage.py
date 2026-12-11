import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1]/'skills/project-improvement-agent/scripts/check_coverage.py'
spec = importlib.util.spec_from_file_location('check_coverage', SCRIPT)
coverage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coverage)


def example():
    return dict(schema_version=1, expected_sources=['active', 'project'],
                sources={'active': dict(pages=[dict(cursor=None, next='p2', more=True, ids=[]),
                                               dict(cursor='p2', next=None, more=False, ids=['a'])]),
                         'project': dict(pages=[dict(cursor=None, next=None, more=False, ids=['a', 'b'])])},
                items=[dict(id=k, stage='inspected', evidence=['message 1–3'], unread=[],
                            decision='no_change', reason='Output matches request') for k in 'ab'])


class CoverageTests(unittest.TestCase):
    def test_empty_page_then_overlap(self):
        data = example()
        before = copy.deepcopy(data)
        result = coverage.reconcile(data)
        self.assertTrue(result['all_listed_inspected'])
        self.assertEqual((result['unique'], result['duplicate_sightings'], result['pages']), (2, 1, 3))
        self.assertEqual(data, before)

    def test_dropped_rows_and_omitted_source(self):
        data = example()
        data['expected_sources'].append('archive')
        data['items'].pop()
        report = coverage.reconcile(data)
        self.assertEqual(report['unaccounted'], ['b'])
        self.assertEqual(report['source_gaps'], {'archive': 'unobserved'})
        self.assertFalse(report['all_listed_inspected'])

    def test_partial_and_blocked(self):
        data = example()
        data['items'][0].update(stage='partial', unread=['older turns'], decision='uncertain')
        data['items'][1].update(stage='blocked', evidence=[], unread=['no access'], decision='uncertain')
        data['sources']['active']['pages'].pop()
        result = coverage.reconcile(data)
        self.assertEqual(result['uncertain'], ['a', 'b'])
        self.assertEqual(result['source_gaps'], {'active': 'more pages'})
        self.assertFalse(result['all_listed_inspected'])

    def test_contradictions(self):
        for change in [dict(cursor='bad'), dict(next='p2', more=True), dict(more=True),
                       dict(next='p3'), dict(more=0), dict(ids=[''])]:
            data = example()
            data['sources']['active']['pages'][1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                coverage.reconcile(data)
        for change in [dict(id='a'), dict(id='z'), dict(reason=' '), dict(evidence=[]),
                       dict(unread=['missing']), dict(stage='partial', unread=['attachment']),
                       dict(stage='listed', decision='uncertain', unread=['all'])]:
            data = example()
            data['items'][1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                coverage.reconcile(data)

    def test_empty_listing_cannot_pass(self):
        data = example()
        data.update(items=[], sources={key:dict(pages=[dict(cursor=None, next=None, more=False, ids=[])])
                                       for key in data['expected_sources']})
        self.assertFalse(coverage.reconcile(data)['all_listed_inspected'])

    def test_cli_does_not_rewrite_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'ledger.json'
            partial = example()
            partial['sources']['project']['gap'] = 'provider truncated'
            for content, exit_code in [(json.dumps(example()), 0), (json.dumps(partial), 3),
                                       ('{"a":1,"a":2}', 2), ('{}', 2)]:
                path.write_text(content, encoding='utf-8')
                run = subprocess.run([sys.executable, '-B', str(SCRIPT), str(path)],
                                     cwd=tmp, capture_output=True, timeout=10)
                self.assertEqual(run.returncode, exit_code, run.stderr)
                self.assertEqual(path.read_text(encoding='utf-8'), content)
