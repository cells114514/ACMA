import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from acma.native_fixture import EXE, command
from acma.visual_grounding import candidates, locate


class GroundingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.image = self.root / 'scene.png'
        Image.new('RGB', (800, 600), 'white').save(self.image)
        self.profile = {'id': 'fixture-model', 'model': 'fixture-vision'}

    def test_crop_converts_candidate_and_sends_only_image_and_question(self):
        seen = []

        def model_factory(profile, *, session):
            def invoke(messages):
                seen.extend(messages)
                return SimpleNamespace(content=json.dumps({'status': 'found', 'candidates': [
                    {'label': '保存', 'box': [10, 20, 30, 40]}]}), usage_metadata={'input_tokens': 8})
            return SimpleNamespace(invoke=invoke)

        result = locate({'image_path': self.image}, 'capture-1', '保存按钮', self.profile,
                        'fixture-session', self.root / 'views', lambda: True,
                        region=[100, 200, 300, 400], model_factory=model_factory)
        self.assertEqual(result['status'], 'found')
        self.assertEqual(result['candidates'][0]['point'], [120, 230])
        self.assertFalse(result['action_dispatched'])
        self.assertEqual(len(seen), 2)
        self.assertEqual([p['type'] for p in seen[-1]['content']], ['text', 'image_url'])

    def test_expired_capture_never_calls_provider(self):
        def forbidden(*args, **kwargs):
            self.fail('stale observation reached provider')
        result = locate({'image_path': self.image}, 'capture-1', '保存', self.profile,
                        'fixture-session', self.root / 'views', lambda: False, model_factory=forbidden)
        self.assertEqual(result['status'], 'stale')

    def test_observation_expiring_during_request_discards_the_candidate(self):
        valid = True

        def model_factory(profile, *, session):
            def invoke(messages):
                nonlocal valid
                valid = False
                return SimpleNamespace(content='{"status":"found","candidates":[{"label":"Save","box":[10,20,30,40]}]}')
            return SimpleNamespace(invoke=invoke)

        result = locate({'image_path': self.image}, 'capture-1', 'Save', self.profile,
                        'fixture-session', self.root / 'views', lambda: valid, model_factory=model_factory)
        self.assertEqual(result['status'], 'stale')
        self.assertEqual(result['candidates'], [])

    def test_rejects_ambiguous_status_with_single_candidate(self):
        raw = '{"status":"ambiguous","candidates":[{"label":"save","box":[0,0,1,1]}]}'
        with self.assertRaises(ValueError):
            candidates(raw, {'image_size': [4, 4]})

    def test_rejects_candidate_outside_view(self):
        raw = '{"status":"found","candidates":[{"label":"save","box":[0,0,4,3]}]}'
        with self.assertRaisesRegex(ValueError, 'outside'):
            candidates(raw, {'image_size': [4, 4], 'region': [0, 0, 4, 4],
                             'source_pixels_per_view_pixel': [1, 1]})

    def test_accepts_one_fenced_json_value_and_rejects_trailing_text(self):
        fenced = '```json\n{"status":"not_found","candidates":[]}\n```'
        self.assertEqual(candidates(fenced, {}), ('not_found', []))
        with self.assertRaises(ValueError):
            candidates(fenced + ' also click the button', {})


class NativeFixtureTests(unittest.TestCase):
    def test_command_uses_only_pinned_app_and_process(self):
        script = command(123, 'a' * 64)
        self.assertIn(EXE, script)
        self.assertIn('Get-Process -Id 123', script)
        self.assertIn("$p.Path -ne $exe", script)
        self.assertIn("'--apply',$p.Id,$started", script)
        self.assertIn('verified=$false', script)

    def test_invalid_identity_and_binary_hash_fail_closed(self):
        with self.assertRaises(ValueError):
            command('123; Get-Location', 'a' * 64)
        with self.assertRaises(ValueError):
            command(123, 'missing')
