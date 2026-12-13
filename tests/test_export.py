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

    def tree(self, key):
        def node(parent, role, text=SECRET, kind='text'):
            return dict(parent=parent, message=dict(author=dict(role=role),
                        content=dict(content_type=kind, parts=[text])))
        return dict(id=key, current_node='answer', mapping={
            'root': dict(parent=None, message=None),
            'ask': node('root', 'user'), 'answer': node('ask', 'assistant'),
            'branch': node('root', 'user'), 'idea': node('branch', 'assistant'),
            'other': node('ask', 'assistant', kind='thoughts'),
            'action': node('ask', 'tool'), 'invisible': node('root', 'system')})

    def inspect(self, code, *rows):
        self.write(self.ledger, ledger(*(r['id'] for r in rows)))
        self.write(self.export, list(rows))
        return self.cli(code, self.export, '--inspect-branches')['branch_check']

    def test_branch_check_is_optional_and_excludes_nonconversation_nodes(self):
        data = self.inspect(0, self.tree(A))
        self.assertEqual(data['selected'], dict(user=1, assistant=1, user_text=1, assistant_text=1))
        self.assertEqual(data['alternate'], data['selected'])
        self.assertEqual(data['with_alternates'], [A])
        self.assertEqual(data['needs_followup'], [])
        self.assertNotIn('branch_check', self.cli(0, self.export))

    def test_selected_branch_does_not_borrow_text_from_other_branches(self):
        conversation = self.tree(A)
        nodes = conversation['mapping']
        nodes['ask']['message']['content']['parts'] = ['   ']
        nodes['answer']['message']['metadata'] = dict(is_visually_hidden_from_conversation=True)
        report = self.inspect(3, conversation)
        self.assertEqual(report['selected']['user_text'], 0)
        self.assertEqual(report['selected']['assistant'], 0)
        self.assertEqual(report['no_selected_user_text'], [A])
        self.assertEqual(report['no_selected_assistant_text'], [A])
        self.assertEqual(report['needs_followup'], [A])

    def test_bad_ancestry_has_no_invented_branch_counts(self):
        for error in ('orphan', 'cycle', 'detached-cycle', 'multiple-roots', 'current', 'parent', 'id', 'empty'):
            with self.subTest(error=error):
                bad = self.tree(A)
                nodes = bad['mapping']
                if error == 'orphan':
                    nodes['ask']['parent'] = 'missing'
                elif error == 'cycle':
                    nodes['ask']['parent'] = 'answer'
                elif error == 'detached-cycle':
                    nodes['branch']['parent'] = 'idea'
                elif error == 'multiple-roots':
                    nodes['idea']['parent'] = None
                elif error == 'current':
                    bad.pop('current_node')
                elif error == 'parent':
                    del nodes['ask']['parent']
                elif error == 'id':
                    nodes['answer']['id'] = 'ask'
                else:
                    bad['mapping'].clear()
                report = self.inspect(3, bad, self.tree(B))
                self.assertEqual(report['unresolved_path'], [A])
                self.assertEqual(report['selected']['user'], 1)
                self.assertEqual(report['with_alternates'], [B])

    def test_upload_references_only_use_same_folder_directory_metadata(self):
        ref = 'file-' + SECRET
        tree = self.tree(A)
        user = tree['mapping']['ask']['message']
        user['metadata'] = dict(attachments=[dict(id=ref, name=SECRET, size=2)])
        user['content']['parts'].append(dict(content_type='image_asset_pointer',
                                           asset_pointer='sediment://' + ref))
        tree['mapping']['idea']['message']['recipient'] = 'tool'
        self.write(self.ledger, ledger(A))
        for entry, count in [('folder/', 1), ('other/', 0), ('folder/../folder/', 0)]:
            with zipfile.ZipFile(self.archive, 'w') as z:
                z.writestr('folder/conversations-000.json', json.dumps([tree]))
                z.writestr(entry + ref + '.dat', b'xx')
            data = self.cli(3, '--inspect-branches', self.archive)['branch_check']
            self.assertEqual(data['alternate']['assistant'], 0)
            self.assertEqual(data['with_references'], [A])
            self.assertEqual(data['reference_count'], 1)
            self.assertEqual(data['directory_matches'], count)
            self.assertEqual(data['unmatched_references'], 1-count)
            self.assertEqual(data['needs_followup'], [A])
        self.assertEqual(self.inspect(3, tree)['unmatched_references'], 1)

    def test_branch_scan_handles_transcripts_and_unrecognized_media(self):
        tree = self.tree(A)
        content = tree['mapping']['ask']['message']['content']
        content.update(content_type='multimodal_text', parts=[
            dict(content_type='audio_transcription', text=SECRET), dict(content_type='unknown')])
        data = self.inspect(3, tree)
        self.assertEqual(data['selected']['user_text'], 1)
        self.assertEqual(data['unclassified_content'], [A])
        self.assertEqual(data['needs_followup'], [A])

    def test_deep_linear_chain_does_not_need_recursive_traversal(self):
        tree = self.tree(A)
        for i in range(3000):
            node = str(i)
            tree['mapping'][node] = dict(parent=tree['current_node'], message=None)
            tree['current_node'] = node
        self.assertEqual(self.inspect(0, tree)['selected']['assistant_text'], 1)

    def test_directory_check_never_opens_payloads_or_counts_ambiguous_entries(self):
        ref = 'file-' + SECRET
        tree = self.tree(A)
        tree['mapping']['ask']['message']['metadata'] = dict(attachments=[dict(id=ref)])
        self.write(self.ledger, ledger(A))
        for kind in ('ordinary', 'duplicate', 'symlink', 'empty'):
            with self.subTest(kind=kind):
                with zipfile.ZipFile(self.archive, 'w') as z:
                    z.writestr('conversations.json', json.dumps([tree]))
                    item = zipfile.ZipInfo(ref + '.dat')
                    if kind == 'symlink':
                        item.external_attr = (stat.S_IFLNK | 0o777) << 16
                    z.writestr(item, b'' if kind == 'empty' else b'bytes')
                    if kind == 'duplicate':
                        with self.assertWarns(UserWarning):
                            z.writestr(ref + '.dat', b'other')
                original = zipfile.ZipFile.open

                def open_json_only(archive, info, *args, **kwargs):
                    self.assertEqual(info.filename, 'conversations.json')
                    return original(archive, info, *args, **kwargs)

                with mock.patch.object(zipfile.ZipFile, 'open', open_json_only):
                    report = export.compare(self.ledger, [self.archive], inspect_branches=True)
                self.assertEqual(report['branch_check']['directory_matches'], int(kind == 'ordinary'))

    def test_unresolved_rows_are_retained_without_mutating_legacy_results(self):
        data = self.inspect(3, dict(id=A), self.tree(B))
        self.assertEqual(data['unresolved_path'], [A])
        self.assertEqual(data['needs_followup'], [A])
        old = export.compare(self.ledger, [self.export])
        new = export.compare(self.ledger, [self.export], inspect_branches=True)
        self.assertEqual(old, {k: v for k, v in new.items() if k != 'branch_check'})

    def test_hidden_and_nonfinal_alternatives_are_excluded(self):
        tree = self.tree(A)
        tree['mapping']['branch']['message']['metadata'] = dict(is_visually_hidden_from_conversation=True)
        tree['mapping']['idea']['message']['channel'] = 'analysis'
        data = self.inspect(0, tree)
        self.assertEqual(data['with_alternates'], [])
        self.assertEqual(sum(data['alternate'].values()), 0)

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
