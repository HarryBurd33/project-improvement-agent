"""All ledger IDs, content and archives here are fabricated for local tests."""
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile


SCRIPT = Path(__file__).resolve().parents[1]/'skills/project-improvement-agent/scripts/check_export.py'
with mock.patch.object(sys, 'path', [str(SCRIPT.parent)] + sys.path):
    import check_export as export

A, B, C = ('a0000000-0000-4000-8000-' + str(i).zfill(12) for i in range(3))
SECRET = 'private-fictional-fixture'
PREFIX = 'chatgpt:chat:'


def ledger(*ids):
    keys = [PREFIX + key for key in ids]
    source = dict(pages=[dict(cursor=None, more=False, next=None,
                              ids=keys + keys[:1] + ['other:chat:' + C, 'project:' + SECRET])])
    return dict(schema_version=1, expected_sources=[SECRET], sources={SECRET: source},
                items=[dict(id=key, stage='listed', decision='uncertain', reason=SECRET,
                            evidence=[], unread=[SECRET]) for key in keys])


def row(key):
    return dict(conversation_id=key, title=SECRET,
                mapping={'root': dict(message=None), 'branch': dict(message=dict(content=SECRET))})


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.ledger = self.root/(SECRET + '.json')
        self.export = self.root/'conversations.json'
        self.archive = self.root/(SECRET + '.zip')
        self.write(self.ledger, ledger(A, B))
        self.write(self.export, [row(A), row(B)])

    def write(self, path, data):
        path.write_text(json.dumps(data), encoding='utf-8')

    def cli(self, expected, *args):
        before = {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()}
        result = subprocess.run([sys.executable, '-B', str(SCRIPT), str(self.ledger), *map(str, args)],
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stderr)
        for private in (str(self.root), SECRET, 'Traceback'):
            self.assertNotIn(private, result.stdout + result.stderr)
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()})
        if expected == 2:
            self.assertEqual(result.stdout, '')
            self.assertTrue(result.stderr)
        else:
            self.assertEqual(result.stderr, '')
            return json.loads(result.stdout)

    def test_exact_match_is_not_a_review(self):
        data = self.cli(0, self.export)
        self.assertEqual(data['overlap'], [A, B])
        self.assertEqual((data['overlap_count'], data['inventory_only_count'], data['export_only_count']), (2, 0, 0))
        self.assertEqual(data['message_object_nodes'], 2)
        self.assertEqual(data['ledger_overall'], dict(unique=4, duplicate_sightings=1, excluded_unique=2,
                         source_gaps=0, unaccounted=2, unread=2, uncertain=2))
        self.assertNotIn('all_listed_inspected', data)

    def test_zip_shards_and_duplicate_rows_do_not_hide_id_gaps(self):
        with zipfile.ZipFile(self.archive, 'w', compression=zipfile.ZIP_DEFLATED) as out:
            out.writestr('folder/conversations-001.json', json.dumps([row(C)]))
            out.writestr('folder/conversations-000.json', json.dumps([row(A), row(A.upper())]))
            out.writestr('other-' + SECRET + '.txt', SECRET)
        data = self.cli(3, self.archive)
        self.assertEqual(data['overlap'], [A])
        self.assertEqual(data['inventory_only'], [B])
        self.assertEqual(data['export_only'], [C])
        self.assertEqual((data['overlap_count'], data['inventory_only_count'], data['export_only_count']), (1, 1, 1))
        self.assertEqual(data['duplicate_export_ids'], [A])
        self.assertEqual((data['export_unique'], data['export_rows'], data['duplicate_export_sightings']), (2, 3, 1))
        self.assertEqual(data['message_object_nodes'], 3)
        self.assertEqual(data['missing_part_indices'], [])

    def test_supplied_shards_only_and_no_implicit_directory_scan(self):
        files = [self.root/('conversations-%03d.json' % i) for i in range(3)]
        for path, data in zip(files, [[row(A)], [], [row(B)]]):
            self.write(path, data)
        self.assertEqual(self.cli(3, files[0], files[2])['missing_part_indices'], [1])
        self.assertEqual(self.cli(0, *reversed(files))['parts'], 3)
        self.cli(2, files[0], files[0])
        self.cli(2, files[0], self.export)

    def test_no_title_or_message_needed_for_id_reconciliation(self):
        self.write(self.export, [dict(id=A, conversation_id=None), dict(id=B, mapping={'x': {}})])
        data = self.cli(3, self.export)
        self.assertEqual(data['overlap'], [A, B])
        self.assertEqual((data['rows_without_mapping'], data['nodes_without_message_field']), (1, 1))
        data = self.cli(3, self.export, '--prefix', 'other:chat:')
        self.assertEqual(data['inventory_only'], [C])
        self.assertEqual(data['export_only'], [A, B])

    def test_boundary_gaps_still_block_an_exact_match(self):
        data = ledger(A, B)
        data['expected_sources'].append('archive')
        data['items'].pop()
        self.write(self.ledger, data)
        report = self.cli(3, self.export)
        self.assertEqual(report['ledger_overall']['source_gaps'], 1)
        self.assertEqual(report['ledger_overall']['unaccounted'], 3)
        self.write(self.export, [])
        self.write(self.ledger, ledger())
        self.assertEqual(self.cli(3, self.export)['overlap'], [])

    def test_present_empty_and_null_only_mappings_are_distinct_from_missing(self):
        self.write(self.export, [dict(id=A, mapping={}), dict(id=B, mapping={'root': {'message': None}})])
        data = self.cli(3, self.export)
        self.assertEqual(data['rows_with_mapping_but_no_message_objects'], 2)
        self.assertEqual(data['rows_without_mapping'], 0)
        self.assertEqual(data['message_object_nodes'], 0)

    def test_replaced_and_resized_inputs_are_refused(self):
        replacement = self.root/'synthetic-replacement.json'
        replacement.write_bytes(self.export.read_bytes())
        with self.assertRaises(export.Invalid):
            with export.ordinary(self.export) as (opened, _):
                opened.read()
                replacement.replace(self.export)
        for claimed in (2, 4):
            with self.assertRaises(export.Invalid):
                export.PartReader(io.BytesIO(b'abc'), claimed).read()

    def test_array_yields_before_reading_remaining_records(self):
        stream = io.StringIO(json.dumps([row(A)] + [row(B)] * 5000))
        records = export.records(stream)
        self.assertEqual(next(records)['conversation_id'], A)
        self.assertLessEqual(stream.tell(), export.CHUNK)

    def test_invalid_ledger_ids_duplicates_and_unsupported_data(self):
        repeated = ledger(A)
        repeated['items'] *= 2
        for data in (repeated, ledger(A, A.upper()), ledger(SECRET), dict(schema_version=2)):
            self.write(self.ledger, data)
            self.cli(2, self.export)
        self.ledger.write_text('{"a":0,"a":1}', encoding='utf-8')
        self.cli(2, self.export)

    def test_invalid_export_errors_do_not_echo_input(self):
        for invalid in ('{"unknown":"' + SECRET + '"}', '[] trailing', '[{},]', '[{"id":',
                        '[{"id":"%s","id":"%s"}]' % (A, A), '[{"x": NaN}]',
                        json.dumps([dict(id=A, conversation_id=B)]), json.dumps([dict(id=SECRET)]),
                        json.dumps([dict(id=A, mapping=[])]), json.dumps([dict(title=SECRET)])):
            self.export.write_text(invalid, encoding='utf-8')
            self.cli(2, self.export)
        self.cli(2, '--' + SECRET)
        self.cli(2, self.root / SECRET)
        self.cli(2, self.root)
        link = self.root / (SECRET + '-link')
        link.symlink_to(self.export)
        self.cli(2, link)
        fifo = self.root / (SECRET + '-fifo')
        os.mkfifo(fifo)
        self.cli(2, fifo)

    def test_nonregular_unsupported_and_unsafe_zip_members(self):
        for name in ('../conversations.json', 'conversations-part.json', 'chats.html', 'conversations.json'):
            with zipfile.ZipFile(self.archive, 'w') as out:
                item = zipfile.ZipInfo(name)
                if name == 'conversations.json':
                    item.external_attr = (stat.S_IFLNK | 0o777) << 16
                out.writestr(item, SECRET)
            self.cli(2, self.archive)
        with zipfile.ZipFile(self.archive, 'w') as out:
            out.writestr('root/conversations.json', '[]')
            out.writestr('conversations.json', '[]')
        self.cli(2, self.archive)

    def test_caps_fail_closed_and_large_unicode_records_cross_chunks(self):
        payload = [dict(row(A), title='☃' * (export.CHUNK * 4)), row(B)]
        text = json.dumps(payload, ensure_ascii=False)
        with zipfile.ZipFile(self.archive, 'w', compression=zipfile.ZIP_DEFLATED) as out:
            out.writestr('conversations.json', text.encode('utf-8-sig'))
        self.assertEqual(self.cli(0, self.archive)['overlap'], [A, B])
        for name in ('MAX_JSON', 'MAX_INPUT', 'MAX_DIRECTORY', 'MAX_RECORDS', 'MAX_RECORD', 'MAX_LEDGER'):
            with self.subTest(limit=name), mock.patch.object(export, name, 1):
                with self.assertRaises(export.Invalid):
                    export.compare(self.ledger, [self.archive])
        with mock.patch.object(export, 'CHUNK', 2):
            self.assertEqual(list(export.records(io.StringIO(' \n[   {}, {} ]\n'))), [{}, {}])
            for bad in ('[{},]', '[{}{}]', '[{}', '[{}] []'):
                with self.assertRaises(export.Invalid):
                    list(export.records(io.StringIO(bad)))


if __name__ == '__main__':
    unittest.main()
