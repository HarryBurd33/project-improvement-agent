import contextlib
import importlib.util
import io
from pathlib import Path
import shutil
import json
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('validation',ROOT/'scripts/validate.py')
validation=importlib.util.module_from_spec(spec);spec.loader.exec_module(validation)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)/'package'
        shutil.copytree(ROOT,self.root,ignore=shutil.ignore_patterns('.git','.checkpoint','__pycache__','HANDOFF.md'))
    def tearDown(self):self.tmp.cleanup()
    def check(self):
        with mock.patch.object(validation,'ROOT',self.root),mock.patch.object(validation,'SKILL',self.root/'skills/project-improvement-agent'),contextlib.redirect_stdout(io.StringIO()) as output:
            result=validation.validate()
        return result,output.getvalue()
    def test_missing_markdown_target_fails_publication_gate(self):
        path=self.root/'README.md';path.write_text(path.read_text()+'\n[Broken reference](docs/does-not-exist.md)\n')
        result,output=self.check()
        self.assertEqual(result,1);self.assertIn('missing link README.md -> docs/does-not-exist.md',output)
    def test_missing_inventory_reports_a_failed_gate(self):
        (self.root/'toolbox/index.json').unlink()
        result,output=self.check()
        self.assertEqual(result,1);self.assertIn('unreadable inventory',output)


    def test_unlisted_tracked_file_fails_even_outside_globs(self):
        subprocess.run(['git','init','-q'],cwd=self.root,check=True)
        (self.root/'unlisted.txt').write_text('synthetic')
        subprocess.run(['git','add','unlisted.txt'],cwd=self.root,check=True)
        result,output=self.check()
        self.assertEqual(result,1)
        self.assertIn('unrecognized tracked paths',output)

    def test_link_outside_package_is_rejected(self):
        (self.root.parent/'outside.md').write_text('fixture')
        with (self.root/'README.md').open('a') as out:
            out.write('\n[Escaped](../outside.md)\n')
        self.assertEqual(self.check()[0],1)

    def test_inventory_duplicates_and_missing_dependencies_are_rejected(self):
        path=self.root/'toolbox/index.json'
        index=json.loads(path.read_text())
        index['resources'].append(index['resources'][0])
        index['resources'][0]['dependencies']=['nonexistent-resource']
        path.write_text(json.dumps(index))
        result,output=self.check()
        self.assertEqual(result,1)
        self.assertIn('duplicate inventory',output)
        self.assertIn('unresolved inventory dependency',output)


if __name__=='__main__':unittest.main()
