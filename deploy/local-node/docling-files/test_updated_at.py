"""Persisted timestamp and whole-folder pagination regressions on real WikiFiles."""
from datetime import datetime
import math
import unittest
from unittest.mock import patch

import test_library as fixtures
from test_library import FOLDER, COPY, THREE
from test_worker import worker, ONE, TWO, RAW, RECOVERY
import file_catalog
import file_library


class UpdatedAtTest(unittest.TestCase):
    setUp = fixtures.LibraryTest.setUp
    tearDown = fixtures.LibraryTest.tearDown
    create = fixtures.LibraryTest.create
    folder = fixtures.LibraryTest.folder
    library = fixtures.LibraryTest.library
    failure = fixtures.LibraryTest.failure


def stamp(seconds):
    return file_library.updated_at({'updated': seconds})['updatedAt']


class TimestampTest(UpdatedAtTest):
    def test_save_rename_move_copy_delete_update_only_affected_ancestors(self):
        with patch('time.time', return_value=1700000000):
            folder = self.folder(path='parent/notes')
            first = self.create(path='parent/notes/one.md')
            other = self.create(TWO, 'elsewhere/two.md')
        self.assertEqual(first['updatedAt'], stamp(1700000000))
        parent = next(e for e in self.library()['entries'] if e['path'] == 'parent')
        self.assertEqual(parent['path'], 'parent')
        with patch('time.time', return_value=1700000100):
            # Same bytes are still an accepted, committed save.
            saved = self.docs.execute('PUT', ONE, {'markdown': RAW, 'recovery': RECOVERY}, match=first['etag'])[1]
        self.assertEqual(saved['updatedAt'], stamp(1700000100))
        self.assertNotEqual(saved['etag'], first['etag'])
        self.assertEqual(self.docs.execute('GET', FOLDER, resource='folders')[1]['updatedAt'], saved['updatedAt'])
        self.assertEqual(next(e for e in self.library()['entries'] if e['path'] == 'parent')['updatedAt'], saved['updatedAt'])
        self.assertEqual(self.docs.execute('GET', TWO)[1], other)
        with patch('time.time', return_value=1700000200):
            renamed = self.docs.execute('PATCH', ONE, {'title': 'renamed'}, match=saved['etag'])[1]
        self.assertEqual(renamed['updatedAt'], stamp(1700000200))
        with patch('time.time', return_value=1700000300):
            moved = self.docs.execute('PATCH', ONE, {'path': 'target/one.md'}, match=renamed['etag'])[1]
        self.assertEqual(moved['updatedAt'], stamp(1700000300))
        self.assertEqual(self.docs.execute('GET', FOLDER, resource='folders')[1]['updatedAt'], moved['updatedAt'])
        self.assertEqual(next(e for e in self.library()['entries'] if e['path'] == 'target')['updatedAt'], moved['updatedAt'])
        with patch('time.time', return_value=1700000400):
            copied = self.docs.execute('COPY', ONE, {'id': THREE, 'path': 'parent/notes/copy.md'}, match=moved['etag'])[1]
        self.assertEqual(copied['updatedAt'], stamp(1700000400))
        self.assertEqual(self.docs.execute('GET', ONE)[1], moved)
        with patch('time.time', return_value=1700000500):
            self.docs.execute('DELETE', THREE, match=copied['etag'])
        self.assertEqual(self.docs.execute('GET', FOLDER, resource='folders')[1]['updatedAt'], stamp(1700000500))
        self.assertEqual(self.docs.execute('GET', TWO)[1], other)

    def test_folder_move_and_copy_stamp_subtree_and_parents(self):
        with patch('time.time', return_value=1700000000):
            self.folder(path='old/notes')
            first = self.create(path='old/notes/sub/one.md')
        current = self.docs.execute('GET', FOLDER, resource='folders')[1]
        with patch('time.time', return_value=1700000100):
            moved = self.docs.execute('PATCH', FOLDER, {'path': 'new/notes'}, resource='folders', match=current['etag'])[1]
        self.assertEqual(moved['updatedAt'], stamp(1700000100))
        self.assertEqual(self.docs.execute('GET', ONE)[1]['updatedAt'], moved['updatedAt'])
        for entry in self.library()['entries']:
            self.assertEqual(entry['updatedAt'], moved['updatedAt'])
        with patch('time.time', return_value=1700000200):
            copied = self.docs.execute('COPY', FOLDER, {'id': COPY, 'path': 'copies/notes'}, resource='folders', match=moved['etag'])[1]
        self.assertEqual(copied['updatedAt'], stamp(1700000200))
        self.assertEqual(self.docs.execute('GET', FOLDER, resource='folders')[1], moved)
        child = file_library.copied_id(COPY, ONE)
        self.assertEqual(self.docs.execute('GET', child)[1]['updatedAt'], copied['updatedAt'])
        self.assertEqual(first['contentDigest'], self.docs.execute('GET', child)[1]['contentDigest'])

    def test_legacy_unknown_dates_and_get_leave_catalog_and_etags_unchanged(self):
        first = self.create()
        records = self.files.load()
        records[ONE].pop('updated')
        self.files.publish(records)
        # Simulate an older catalog without explicit inferred parents.
        (self.files.manifest.parent / file_catalog.FOLDERS).unlink()
        before = self.files.manifest.read_bytes()
        one = self.docs.execute('GET', ONE)[1]
        self.assertNotIn('updatedAt', one)
        self.assertNotIn('updatedAt', self.library()['entries'][0])
        self.assertNotIn('updatedAt', self.docs.execute('GET', resource='library', namespace='eumenes', path='notes')[1]['entries'][0])
        self.assertEqual(self.docs.execute('GET')[1]['documents'][0], {k: v for k, v in one.items() if k not in {'markdown', 'recovery'}})
        self.assertEqual(self.docs.execute('GET', ONE)[1], one)
        self.assertEqual(self.files.manifest.read_bytes(), before)
        self.assertFalse((self.files.manifest.parent / file_catalog.FOLDERS).exists())
        # Restart reconstructs no dates and does not synthesize migration time.
        self.docs = worker.Documents(self.data, ['eumenes'])
        self.assertEqual(self.docs.execute('GET', ONE)[1], one)
        for invalid in [None, '', '2026-01-01', 0, -1, True, math.nan, math.inf, 1e100]:
            self.assertEqual(file_library.updated_at({'updated': invalid}), {})
        parsed = datetime.fromisoformat(first['updatedAt'].replace('Z', '+00:00'))
        self.assertIsNotNone(parsed.tzinfo)

    def test_failed_commit_never_updates_document_or_folder_dates(self):
        self.folder()
        first = self.create()
        folder = self.docs.execute('GET', FOLDER, resource='folders')[1]
        with patch.object(file_catalog, 'exchange', side_effect=OSError('injected failure')):
            with self.assertRaises(OSError):
                self.docs.execute('PUT', ONE, {'markdown': 'new', 'recovery': RECOVERY}, match=first['etag'])
        self.assertEqual(self.docs.execute('GET', ONE)[1], first)
        self.assertEqual(self.docs.execute('GET', FOLDER, resource='folders')[1], folder)
        self.failure('etag_mismatch', lambda: self.docs.execute('PATCH', ONE, {'title': 'bad'}, match='"' + '0' * 64 + '"'))
        self.assertEqual(self.docs.execute('GET', FOLDER, resource='folders')[1], folder)

    def test_whole_folder_sort_before_paging_with_ties_and_unknown_dates(self):
        records, folders, groups = {}, {FOLDER: {'namespace': 'eumenes', 'path': 'large'}}, [[], [], []]
        for i in range(247):
            kind = 'folder' if i % 12 == 0 else 'wiki'
            sid = kind + '-' + f'{i:032x}'
            source = {'namespace': 'eumenes', 'path': f'large/{i}' + ('.md' if kind == 'wiki' else '')}
            group = 1 if i < 180 else 0 if i < 220 else 2
            if group != 2:
                source['updated'] = 1700000000 + (100 if group == 0 else 0)
            groups[group].append(sid)
            if kind == 'folder':
                folders[sid] = source
            else:
                records[sid] = self.files.stage({**source, 'id': sid, 'title': 'fixture', 'revision': 'fixture',
                                                'metadata': '{}', 'deleted': 0, 'kind': 'wiki'}, 'fixture')
        self.docs.catalog.commit(records, folders)
        before = {p.name: p.read_bytes() for p in self.files.manifest.parent.iterdir()}
        expected = [sid for group in groups for sid in sorted(group)]
        for limit in [1, 7, 100]:
            ids, after, pages = [], '', []
            while True:
                page = self.docs.execute('GET', resource='library', namespace='eumenes', path='large',
                                         after=after, limit=limit, sort='updated-desc')[1]
                pages.append(len(page['entries']))
                ids.extend(e['id'] for e in page['entries'])
                if not page['nextCursor']:
                    break
                after = page['nextCursor']
            self.assertEqual(ids, expected)
            self.assertEqual(len(set(ids)), 247)
            if limit == 100:
                self.assertEqual(pages, [100, 100, 47])
        default = self.docs.execute('GET', resource='library', namespace='eumenes', path='large')[1]
        explicit = self.docs.execute('GET', resource='library', namespace='eumenes', path='large', sort='id-asc')[1]
        self.assertEqual(default, explicit)
        self.assertEqual([e['id'] for e in default['entries']], sorted(expected)[:100])
        self.failure('invalid_cursor', lambda: self.docs.execute('GET', resource='library', namespace='eumenes', path='large',
                                                               sort='updated-desc', after=ONE))
        self.failure('invalid_sort', lambda: self.docs.execute('GET', resource='library', namespace='eumenes', sort='wrong'))
        self.assertEqual({p.name: p.read_bytes() for p in self.files.manifest.parent.iterdir()}, before)
