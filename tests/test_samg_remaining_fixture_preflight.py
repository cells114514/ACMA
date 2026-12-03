"""The fixture probe reports readiness without issuing any input actions."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from samg_remaining_fixture_preflight import _matching_window, inspect_fixture


class RemainingFixturePreflightTests(unittest.TestCase):
    def probe(self, scenario, *, button=None, wrong_window=False, edge_profile=False):
        web = scenario == 'web'
        app_a = 'msedge.exe' if web else 'acma-fx-a.exe'
        app_b = 'msedge.exe' if web else 'acma-fx-b.exe'
        title_a = 'ACMA-FX-A-68 - Microsoft Edge' if web else 'ACMA-NFX-A-68'
        title_b = 'ACMA-FX-B-68 - Microsoft Edge' if web else 'ACMA-NFX-B-68'
        if web and edge_profile:
            title_a = 'ACMA-FX-A-68 - 个人 - Microsoft\u200b Edge'
            title_b = 'ACMA-FX-B-68 - 个人 - Microsoft\u200b Edge'
        inventory = [
            {'app_name': app_a, 'title': title_a, 'pid': 10, 'window_id': 20},
            {'app_name': app_b, 'title': title_b, 'pid': 11, 'window_id': 22},
        ]
        calls = []

        def read(tool, arguments):
            calls.append(tool)
            if tool == 'list_windows':
                return {'windows': [row for row in inventory
                                    if row['app_name'] == arguments['app']]}
            self.assertEqual(tool, 'get_window_state')
            self.assertEqual((arguments['pid'], arguments['window_id']), (11, 22))
            self.assertEqual(arguments['include_screenshot'], not web)
            return {'window_title': title_b, 'pid': 11, 'window_id': 23 if wrong_window else 22,
                    'elements': [button] if button else []}

        result = inspect_fixture(scenario, read)
        self.assertEqual(calls, ['list_windows', 'get_window_state'] if web else
                         ['list_windows', 'list_windows', 'get_window_state'])
        return result

    def test_web_renderer_button_requires_token(self):
        button = {'role': 'Button', 'label': '点击我', 'enabled': True}
        self.assertEqual(self.probe('web', button=button)['reason'], 'web_button_token_missing')
        self.assertTrue(self.probe('web', button={**button, 'element_token': 'fixture-token'})['ready'])

    def test_web_shell_buttons_do_not_establish_readiness(self):
        report = self.probe('web', button={'role': 'Button', 'label': '刷新', 'enabled': True})
        self.assertEqual(report['reason'], 'fixture_button_missing_duplicate_or_disabled')

    def test_coordinate_readiness_requires_screenshot_geometry_and_same_window(self):
        button = {'role': 'Button', 'label': '点击我', 'enabled': True}
        report = self.probe('coordinate', button=button)
        self.assertEqual(report['reason'], 'coordinate_button_screenshot_frame_missing')
        button['screenshot_frame'] = {'x': 12, 'y': 14, 'w': 40, 'h': 22}
        self.assertTrue(self.probe('coordinate', button=button)['ready'])
        self.assertEqual(self.probe('coordinate', button=button, wrong_window=True)['reason'],
                         'b_window_identity_unverified')


    def test_coordinate_probe_distinguishes_reset_from_missing_window(self):
        title = 'ACMA-NFX-B-68'
        app = 'acma-fx-b.exe'
        row = {'title': title, 'pid': 11, 'hwnd': 22}
        window, error = _matching_window([row], title, app)
        self.assertIsNone(error)
        self.assertEqual(window['window_id'], 22)
        _, error = _matching_window([{**row, 'title': '已点击'}], title, app)
        self.assertEqual(error, 'coordinate_fixture_already_clicked')
        _, error = _matching_window([], title, app)
        self.assertEqual(error, f'expected_one_window:{title}:found=0')

    def test_edge_profile_suffix_is_accepted_but_hidden_tabs_do_not_count(self):
        button = {'role': 'Button', 'label': '点击我', 'enabled': True,
                  'element_token': 'fixture-token'}
        self.assertTrue(self.probe('web', button=button, edge_profile=True)['ready'])
        single = {'title': 'ACMA-FX-B-68 和另外 1 个页面 - 个人 - Microsoft\u200b Edge',
                  'pid': 11, 'window_id': 22}
        for title in ('ACMA-FX-A-68', 'ACMA-FX-B-68'):
            with self.subTest(title=title):
                window, error = _matching_window([single], title, 'msedge.exe')
                self.assertIsNone(window)
                self.assertEqual(error, f'expected_one_window:{title}:found=0')
