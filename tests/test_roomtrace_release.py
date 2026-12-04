import hashlib,json,tempfile,unittest,zipfile
from pathlib import Path
from roomtrace.cli import SUMMARY_ARMS, _verify_prediction_rows, install_archive

class ReleaseBoundaryTests(unittest.TestCase):
    def archive(self,base,name,data,digest=None):
        path=base/'asset.zip'
        record={'path':name,'bytes':len(data),'sha256':digest or hashlib.sha256(data).hexdigest()}
        with zipfile.ZipFile(path,'w') as z:
            z.writestr(name,data);z.writestr('release-files.json',json.dumps([record]))
        return path

    def test_refuses_path_escape(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);z=self.archive(root,'output/layout-recon/../../../escape.txt',b'x')
            with self.assertRaises(ValueError):install_archive(z,root/'dest')
            self.assertFalse((root/'escape.txt').exists())

    def test_hash_mismatch_never_installs(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);z=self.archive(root,'output/layout-recon/model.pt',b'bad','0'*64)
            with self.assertRaises(ValueError):install_archive(z,root/'dest')
            self.assertFalse((root/'dest/output/layout-recon/model.pt').exists())

    def test_different_local_artifact_is_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);name='output/layout-recon/model.pt';z=self.archive(root,name,b'new')
            target=root/'dest'/name;target.parent.mkdir(parents=True);target.write_bytes(b'old')
            with self.assertRaises(ValueError):install_archive(z,root/'dest')
            self.assertEqual(target.read_bytes(),b'old')

    def test_verified_artifact_installs(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);name='output/layout-recon/model.pt';z=self.archive(root,name,b'exact')
            self.assertEqual(install_archive(z,root/'dest'),1)
            self.assertEqual((root/'dest'/name).read_bytes(),b'exact')

class ArchivedSummaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'manifest.json'
        self.rows_path = self.root / 'rows.jsonl'
        self.truth = {'chair#0': [1.0, 1.0, 1.5, 1.5]}
        data = json.dumps({'boxes': self.truth}).encode()
        (self.root / 'target.json').write_bytes(data)
        self.requests = [
            dict(id='usable', group='g1', coverage_target=.25, contacts_requested=0,
                 status='ok', target='target.json', target_sha256=hashlib.sha256(data).hexdigest()),
            dict(id='failed', group='g2', coverage_target=1., contacts_requested=2, status='timeout'),
        ]
        self.rows = []
        for arm in SUMMARY_ARMS:
            for req in self.requests:
                usable = req['status'] == 'ok'
                self.rows.append({
                    **{key: req[key] for key in ('id', 'group', 'coverage_target', 'contacts_requested')},
                    **(self.score(self.truth, self.truth) if usable else self.failed_score()),
                    'arm': arm, 'usable': usable, 'boxes': self.truth.copy() if usable else {},
                    'status': 'ok' if usable else 'acquisition_failed',
                })

    def score(self, boxes, truth):
        self.assertEqual(truth, self.truth)
        return dict(whole_room=1, whole_footprint=1, f1=1., footprint_f1=1.)

    @staticmethod
    def failed_score():
        return dict(whole_room=0, whole_footprint=0, f1=0., footprint_f1=0.)

    def summarize_rows(self, rows):
        self.rows_path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        return _verify_prediction_rows(self.path, self.requests, self.rows_path, self.score, self.failed_score)

    def test_recomputed_scores_and_failed_requests_are_retained(self):
        # The archive's comparison tolerance is not used as a score adjustment.
        self.rows[0]['f1'] -= 1e-12
        records = self.summarize_rows(self.rows)
        self.assertEqual(len(records), 6)
        self.assertEqual(records[0]['f1'], 1.)
        failed = [row for row in records if row['id'] == 'failed']
        self.assertEqual(len(failed), 3)
        self.assertTrue(all(not row['usable'] and row['whole_room'] == 0 for row in failed))

    def test_empty_archive_and_missing_baseline_are_refused(self):
        for rows in ([], [row for row in self.rows if row['arm'] != 'frozen_D']):
            with self.subTest(n_rows=len(rows)):
                with self.assertRaisesRegex(ValueError, 'Incomplete requested denominator'):
                    self.summarize_rows(rows)

    def test_empty_manifest_is_refused(self):
        self.requests = []
        with self.assertRaisesRegex(ValueError, 'empty request manifest'):
            self.summarize_rows([])

    def test_one_missing_request_is_refused_even_if_acquisition_failed(self):
        with self.assertRaisesRegex(ValueError, 'missing 1 of 2 requests'):
            self.summarize_rows(self.rows[:-1])

    def test_duplicate_and_unknown_rows_are_refused(self):
        cases = [
            (self.rows + [self.rows[0]], 'Duplicate arm/request'),
            ([dict(self.rows[0], id='unexpected')] + self.rows[1:], 'Unknown request ID'),
            ([dict(self.rows[0], arm='unexpected')] + self.rows[1:], 'Unknown evaluation arm'),
        ]
        for rows, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    self.summarize_rows(rows)

    def test_manifest_disagreement_is_refused(self):
        for field, value in [('group', 'wrong'), ('usable', False),
                             ('coverage_target', 1.), ('contacts_requested', 6)]:
            rows = [{**self.rows[0], field: value}, *self.rows[1:]]
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, f'Archived {field} disagrees'):
                    self.summarize_rows(rows)

    def test_missing_invalid_or_altered_numeric_evidence_is_refused(self):
        for field, value, error in [
            ('boxes', {'chair#0': [float('nan'), 1., 1.5, 1.5]}, 'Invalid predicted boxes'),
            ('f1', float('nan'), 'Archived score mismatch'),
            ('f1', '1', 'Archived score mismatch'),
            ('f1', .5, 'Archived score mismatch'),
        ]:
            with self.subTest(field=field, value=value):
                with self.assertRaisesRegex(ValueError, error):
                    self.summarize_rows([{**self.rows[0], field: value}, *self.rows[1:]])

    def test_target_hash_and_failed_acquisition_consistency(self):
        rows = [self.rows[0], dict(self.rows[1], status='ok'), *self.rows[2:]]
        with self.assertRaisesRegex(ValueError, 'Archived acquisition status disagrees'):
            self.summarize_rows(rows)
        (self.root / 'target.json').write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Target hash mismatch for usable'):
            self.summarize_rows(self.rows)


if __name__=='__main__':unittest.main()
