#!/usr/bin/env python3
"""Compare designated ChatGPT export IDs with private coverage pages, offline."""
import argparse
from collections import Counter
from contextlib import contextmanager
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import uuid
import zipfile

# Import the sibling checker without creating a cache in a read-only installation.
_previous = sys.dont_write_bytecode
try:
    sys.dont_write_bytecode = True
    from check_coverage import reconcile, unique_keys
finally:
    sys.dont_write_bytecode = _previous


MIB = 1 << 20
MAX_LEDGER = 16 * MIB
MAX_INPUT = 8 * 1024 * MIB          # All supplied export files, including attachments.
MAX_JSON = 1024 * MIB              # Total uncompressed conversation data.
MAX_RECORD = 16 * MIB              # Decoded characters in a single conversation.
MAX_RECORDS = 100_000
MAX_PARTS = 256
MAX_DIRECTORY = 8 * MIB
CHUNK = 64 * 1024
PART = re.compile(r'conversations(?:-([0-9]{3}))?\.json')
SPACE = re.compile(r'[ \t\r\n]*')


class Invalid(ValueError):
    """Only constant, non-sensitive explanations may be sent to the CLI."""


def require(test, reason):
    if not test:
        raise Invalid(reason)


def number(text):
    require(len(text) <= 128, 'unsupported JSON number')
    if re.fullmatch(r'-?[0-9]+', text):
        return int(text)
    result = float(text)
    require(math.isfinite(result), 'nonfinite JSON number')
    return result


def fields(pairs):
    try:
        return unique_keys(pairs)
    except ValueError:
        raise Invalid('duplicate JSON field') from None


DECODER = json.JSONDecoder(object_pairs_hook=fields, parse_constant=number,
                           parse_int=number, parse_float=number)


def canonical(value):
    require(isinstance(value, str) and len(value) == 36, 'expected a hyphenated conversation UUID')
    key = str(uuid.UUID(value))
    require(key == value.lower() and key != str(uuid.UUID(int=0)), 'invalid conversation UUID')
    return key


@contextmanager
def ordinary(path):
    before = os.lstat(path)
    require(stat.S_ISREG(before.st_mode), 'input must be an ordinary file')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with io.FileIO(fd, 'rb') as raw:
        current = os.fstat(fd)
        require(stat.S_ISREG(current.st_mode) and os.path.samestat(before, current), 'input changed')
        yield raw, current.st_size
        after = os.fstat(fd)
        require(os.path.samestat(after, os.lstat(path)) and
                (current.st_size, current.st_mtime_ns) == (after.st_size, after.st_mtime_ns),
                'input changed while reading')


class BoundedDirectory:
    """Guard the eager central-directory read before ZipFile builds its entry list."""
    def __init__(self, raw, size):
        self.raw, self.size = raw, size
        self.seek, self.tell, self.seekable = raw.seek, raw.tell, raw.seekable
        self.opening = True

    def read(self, size=-1):
        if size < 0:
            size = self.size - self.tell()
        require(size >= 0 and (not self.opening or size <= MAX_DIRECTORY),
                'ZIP directory exceeds limit')
        return self.raw.read(size)


class PartReader(io.RawIOBase):
    """Check actual bytes as well as declared sizes, without closing the caller's stream."""
    def __init__(self, raw, size):
        self.raw, self.remaining = raw, size

    def readable(self):
        return True

    def readinto(self, buffer):
        view = memoryview(buffer)[:min(CHUNK, self.remaining + 1)]
        count = self.raw.readinto(view)
        self.remaining -= count
        require(self.remaining >= 0 and (count or not self.remaining), 'conversation part size changed')
        return count


def records(stream):
    """Incrementally decode an array of objects, keeping only one large record."""
    text, pos = '', 0

    def peek():
        nonlocal text, pos
        while True:
            pos = SPACE.match(text, pos).end()
            if pos < len(text):
                return text[pos]
            text, pos = stream.read(CHUNK), 0
            if not text:
                return None

    require(peek() == '[', 'expected a conversation array')
    pos += 1
    if peek() != ']':
        while True:
            require(peek() == '{', 'expected a conversation object')
            while True:
                try:
                    row, end = DECODER.raw_decode(text, pos)
                except json.JSONDecodeError:
                    # Grow geometrically for long records, never load an entire large export.
                    used = len(text) - pos
                    require(used < MAX_RECORD, 'invalid or oversized conversation')
                    more = stream.read(min(max(CHUNK, used), MAX_RECORD - used))
                    require(more, 'invalid or truncated conversation')
                    text, pos = text[pos:] + more, 0
                else:
                    require(end - pos <= MAX_RECORD, 'oversized conversation')
                    pos = end
                    break
            yield row
            del row
            separator = peek()
            if separator == ']':
                break
            require(separator == ',', 'invalid conversation array separator')
            pos += 1
    pos += 1
    require(peek() is None, 'trailing data after conversation array')


def inventory(path, prefix):
    with ordinary(path) as (raw, size):
        require(size <= MAX_LEDGER, 'coverage ledger exceeds limit')
        try:
            data = DECODER.decode(raw.read(MAX_LEDGER + 1).decode('utf-8-sig'))
            checked = reconcile(data)
        except (ValueError, KeyError, TypeError, RecursionError):
            raise Invalid('malformed, repeated or unsupported coverage ledger data') from None
    keys = {key for source in data['sources'].values() for page in source['pages'] for key in page['ids']}
    selected = {key for key in keys if key.startswith(prefix)}
    ids = {canonical(key[len(prefix):]) for key in selected}
    require(len(ids) == len(selected), 'multiple inventory keys normalize to the same UUID')
    return ids, dict(unique=checked['unique'], excluded_unique=len(keys - selected),
                     duplicate_sightings=checked['duplicate_sightings'],
                     source_gaps=len(checked['source_gaps']), unaccounted=len(checked['unaccounted']),
                     unread=len(checked['unread']), uncertain=len(checked['uncertain']))


FILE_ID = re.compile(r'file[-_][a-zA-Z0-9_-]{1,96}')
MEDIA = re.compile(r'(?:file-service|sediment)://(file[-_][a-zA-Z0-9_-]{1,96})')


def selected_path(mapping, leaf):
    """Check every parent chain in linear time, even detached cycles."""
    if not isinstance(leaf, str) or not leaf or leaf not in mapping:
        return None
    roots = 0
    for key, node in mapping.items():
        if not key or 'parent' not in node or node.get('id', key) != key:
            return None
        parent = node['parent']
        if parent is None:
            roots += 1
        elif not isinstance(parent, str) or parent not in mapping:
            return None
    if roots != 1:
        return None
    complete = set()
    result = None
    for start in (leaf, *mapping):
        if start in complete:
            continue
        chain = set()
        while start is not None and start not in complete:
            if start in chain:
                return None
            chain.add(start)
            start = mapping[start]['parent']
        if result is None:
            result = chain
        complete.update(chain)
    return result


def directory_entries(archive):
    """Only count unambiguous, ordinary sibling entries. Never open attachments."""
    entries = {}
    for item in archive.infolist():
        name = item.orig_filename
        if not name.endswith('.dat') or not FILE_ID.fullmatch(name.rsplit('/', 1)[-1][:-4]):
            continue
        regular = (not item.flag_bits & 1 and item.file_size > 0
                   and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                   and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG))
        entries[name] = bool(name not in entries and regular)
    return entries


def classify_message(message, totals, references):
    """Return True for unsupported visible content. Skip non-dialogue records."""
    if message is None:
        return False
    author = message.get('author')
    if not isinstance(author, dict) or not isinstance(author.get('role'), str):
        return True
    role = author['role']
    if role not in ('user', 'assistant') or message.get('recipient') not in (None, 'all'):
        return False
    meta = message.get('metadata')
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        return True
    if meta.get('is_visually_hidden_from_conversation') or message.get('channel') not in (None, 'final'):
        return False
    content = message.get('content')
    if not isinstance(content, dict):
        return True
    kind = content.get('content_type')
    if kind in ('thoughts', 'reasoning_recap'):
        return False
    if kind not in ('text', 'multimodal_text') or not isinstance(content.get('parts'), list):
        return True
    totals[role] += 1
    text = False
    unknown = False
    for part in content['parts']:
        if isinstance(part, str):
            text |= bool(part.strip())
        elif isinstance(part, dict) and part.get('content_type') == 'audio_transcription':
            value = part.get('text')
            if isinstance(value, str):
                text |= bool(value.strip())
            else:
                unknown = True
        elif isinstance(part, dict) and isinstance(part.get('asset_pointer'), str):
            match = MEDIA.fullmatch(part['asset_pointer'])
            if match:
                references.add(match[1])
            else:
                unknown = True
        else:
            unknown = True
    if text:
        totals[role + '_text'] += 1
    attachments = meta.get('attachments')
    if attachments is not None:
        if not isinstance(attachments, list):
            return True
        for attachment in attachments:
            key = attachment.get('id') if isinstance(attachment, dict) else None
            if isinstance(key, str) and FILE_ID.fullmatch(key):
                references.add(key)
            else:
                unknown = True
    return unknown


def empty_totals():
    return Counter(user=0, assistant=0, user_text=0, assistant_text=0)


class BranchCheck:
    """Keep only aggregate counts and sets of canonical conversation IDs."""
    def __init__(self):
        self.selected, self.alternate = empty_totals(), empty_totals()
        self.references = self.matches = 0
        self.flags = {flag: set() for flag in (
            'unresolved_path', 'with_alternates', 'no_selected_user_text',
            'no_selected_assistant_text', 'with_references', 'unclassified_content',
            'with_unmatched_references')}

    def record(self, key, row, directory, folder):
        mapping = row.get('mapping') or {}
        path = selected_path(mapping, row.get('current_node'))
        if path is None:
            self.flags['unresolved_path'].add(key)
            return
        selected, alternate, references = empty_totals(), empty_totals(), set()
        for node_id, node in mapping.items():
            counts = selected if node_id in path else alternate
            if classify_message(node.get('message'), counts, references):
                self.flags['unclassified_content'].add(key)
        self.selected.update(selected)
        self.alternate.update(alternate)
        if alternate['user'] or alternate['assistant']:
            self.flags['with_alternates'].add(key)
        for role in ('user', 'assistant'):
            if not selected[role + '_text']:
                self.flags['no_selected_' + role + '_text'].add(key)
        if references:
            self.flags['with_references'].add(key)
            matches = sum(1 for ref in references if directory.get(folder + ref + '.dat'))
            self.references += len(references)
            self.matches += matches
            if matches < len(references):
                self.flags['with_unmatched_references'].add(key)

    def report(self):
        followup = set().union(*(v for k, v in self.flags.items() if k != 'with_alternates'))
        return dict(selected=dict(self.selected), alternate=dict(self.alternate),
                    reference_count=self.references, directory_matches=self.matches,
                    unmatched_references=self.references - self.matches,
                    needs_followup=sorted(followup),
                    **{k: sorted(v) for k, v in self.flags.items()})



class Export:
    def __init__(self, inspect_branches=False):
        self.branches = BranchCheck() if inspect_branches else None
        self.parts = set()
        self.ids = Counter()
        self.input_bytes = self.json_bytes = self.rows = 0
        self.missing_mapping = self.empty_mapping = self.message_nodes = self.missing_message = 0

    def part(self, filename, size, raw, directory=None, folder=''):
        match = PART.fullmatch(filename)
        require(match, 'unsupported conversation part name')
        index = int(match[1]) if match[1] else None
        require(index not in self.parts, 'duplicate conversation part')
        require(not self.parts or (None not in self.parts and index is not None),
                'mixed single and sharded exports')
        self.parts.add(index)
        self.json_bytes += size
        require(len(self.parts) <= MAX_PARTS and self.json_bytes <= MAX_JSON,
                'conversation part or uncompressed byte limit exceeded')
        with io.TextIOWrapper(io.BufferedReader(PartReader(raw, size)), encoding='utf-8-sig') as text:
            for row in records(text):
                self.rows += 1
                require(self.rows <= MAX_RECORDS, 'conversation row limit exceeded')
                keys = {canonical(row[k]) for k in ('id', 'conversation_id') if row.get(k) is not None}
                require(len(keys) == 1, 'missing or conflicting conversation IDs')
                key = keys.pop()
                self.ids[key] += 1
                mapping = row.get('mapping')
                if mapping is None:
                    self.missing_mapping += 1
                    if self.branches:
                        self.branches.flags['unresolved_path'].add(key)
                    continue
                require(isinstance(mapping, dict), 'unsupported conversation mapping')
                previous = self.message_nodes
                for node in mapping.values():
                    require(isinstance(node, dict), 'invalid mapping node')
                    if 'message' not in node:
                        self.missing_message += 1
                    elif node['message'] is not None:
                        require(isinstance(node['message'], dict), 'invalid message object')
                        self.message_nodes += 1
                if self.message_nodes == previous:
                    self.empty_mapping += 1
                if self.branches:
                    self.branches.record(key, row, directory or {}, folder)

    def add(self, path):
        with ordinary(path) as (raw, size):
            self.input_bytes += size
            require(self.input_bytes <= MAX_INPUT, 'combined export file limit exceeded')
            if path.suffix.lower() != '.zip':
                self.part(path.name, size, raw)
                return
            bounded = BoundedDirectory(raw, size)
            with zipfile.ZipFile(bounded) as archive:
                bounded.opening = False
                directory = directory_entries(archive) if self.branches else None
                found = False
                for item in archive.infolist():
                    name = item.orig_filename
                    leaf = name.replace('\\', '/').split('/')[-1]
                    if not leaf.lower().startswith('conversations') or '.json' not in leaf.lower():
                        continue
                    require('\\' not in name and all(piece not in ('', '.', '..') for piece in name.split('/'))
                            and '\x00' not in name and ':' not in name, 'unsupported ZIP member path')
                    require(not item.flag_bits & 1 and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                            and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG),
                            'unsupported ZIP conversation member')
                    with archive.open(item) as member:
                        self.part(leaf, item.file_size, member, directory, name[:-len(leaf)])
                    found = True
                require(found, 'no supported conversation parts in ZIP')


def compare(ledger, paths, prefix='chatgpt:chat:', inspect_branches=False):
    require(isinstance(prefix, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,127}:', prefix),
            'expected a namespace prefix ending in a colon')
    require(0 < len(paths) <= MAX_PARTS, 'invalid number of export files')
    ids, coverage = inventory(ledger, prefix)
    export = Export(inspect_branches)
    for path in paths:
        export.add(path)
    seen = set(export.ids)
    missing = [] if None in export.parts else sorted(set(range(max(export.parts) + 1)) - export.parts)
    duplicates = sorted(key for key, count in export.ids.items() if count > 1)
    overlap, inventory_only, export_only = sorted(ids & seen), sorted(ids - seen), sorted(seen - ids)
    report = dict(schema_version=1, ledger_overall=coverage, inventory_unique=len(ids),
                  export_rows=export.rows, export_unique=len(seen), parts=len(export.parts),
                  missing_part_indices=missing, duplicate_export_ids=duplicates,
                  duplicate_export_sightings=export.rows - len(seen),
                  overlap=overlap, overlap_count=len(overlap), inventory_only=inventory_only,
                  inventory_only_count=len(inventory_only), export_only=export_only,
                  export_only_count=len(export_only), rows_without_mapping=export.missing_mapping,
                  rows_with_mapping_but_no_message_objects=export.empty_mapping,
                  nodes_without_message_field=export.missing_message, message_object_nodes=export.message_nodes,
                  scope='Declared pages and supplied parts only. Counts include all mapped branches and duplicate rows. '
                        'No review, authorization, export completeness or final shard is established.')
    if export.branches:
        report['branch_check'] = export.branches.report()
    return report


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'Invalid arguments. See --help.\n')


def main():
    parser = Parser(description=__doc__)
    parser.add_argument('ledger', type=Path, help='private check_coverage.py ledger')
    parser.add_argument('exports', type=Path, nargs='+', help='ZIP, conversations.json or numbered JSON parts')
    parser.add_argument('--prefix', default='chatgpt:chat:', help='exact inventory namespace, default chatgpt:chat:')
    parser.add_argument('--inspect-branches', action='store_true',
                        help='count selected and alternate dialogue and flag unresolved text and attachments')
    args = parser.parse_args()
    try:
        report = compare(args.ledger, args.exports, args.prefix, args.inspect_branches)
    except Invalid as exc:
        print('Invalid input: ' + str(exc), file=sys.stderr)
        return 2
    except Exception:
        # Decoder, filesystem and compression errors may include text, member names or local paths.
        print('Unreadable or malformed ledger or export.', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    gaps = (not report['overlap'] or report['inventory_only'] or report['export_only'] or
            report['missing_part_indices'] or report['duplicate_export_ids'] or
            report['rows_without_mapping'] or report['nodes_without_message_field'] or
            report['rows_with_mapping_but_no_message_objects'] or
            report['ledger_overall']['source_gaps'] or
            report.get('branch_check', {}).get('needs_followup'))
    return 3 if gaps else 0


if __name__ == '__main__':
    sys.exit(main())
