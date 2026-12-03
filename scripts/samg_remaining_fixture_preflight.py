"""Read-only readiness for the deferred SAMG web and coordinate scenarios.

Run on the ACMA host. This probe never arms a batch, changes focus, or sends input.
A ready result establishes that the fixture can be observed, not that a click
or switching chain has passed. Screenshot data and connection settings are not
printed.
"""
import argparse
import json
import math
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = {
    "coordinate_injected": ["acma-fx-b.exe", None, "ACMA-NFX-B-68"],
    'web': ('msedge.exe', 'ACMA-FX-A-68', 'ACMA-FX-B-68'),
    'coordinate': ('acma-fx-b.exe', None, 'ACMA-NFX-B-68'),
}


def _title_matches(actual, expected, app):
    if app != 'msedge.exe':
        return actual == expected
    # Edge can append a profile and insert a zero-width character in its name.
    # The title prefix must still be the exact fixture, with no tab-count suffix.
    title = str(actual or '').replace('\u200b', '')
    if title == expected:
        return True
    parts = title.split(' - ')
    return (len(parts) in (2, 3) and parts[0] == expected
            and parts[-1] == 'Microsoft Edge'
            and (len(parts) == 2 or bool(parts[1].strip())))


def _matching_window(windows, title, app):
    # The caller already asked the driver for this app. Some inventory rows
    # omit app_name or expose the window handle under hwnd.
    app_rows = [row for row in windows
                if not (name := str(row.get('app_name') or row.get('app') or '').lower())
                or name == app]
    hits = [row for row in app_rows if _title_matches(row.get('title'), title, app)]
    if len(hits) != 1:
        if app == 'acma-fx-b.exe' and not hits and len(app_rows) == 1:
            if app_rows[0].get('title') == '已点击':
                return None, 'coordinate_fixture_already_clicked'
            return None, 'coordinate_fixture_title_mismatch'
        return None, f'expected_one_window:{title}:found={len(hits)}'
    row = hits[0]
    window_id = row.get('window_id') or row.get('hwnd')
    if not row.get('pid') or not window_id:
        return None, f'window_identity_missing:{title}'
    return {**row, 'window_id': window_id}, None


def _usable_frame(frame):
    if not isinstance(frame, dict):
        return False
    values = [frame.get(key) for key in ('x', 'y', 'w', 'h')]
    return (all(type(value) in (int, float) and math.isfinite(value) for value in values)
            and values[0] >= 0 and values[1] >= 0 and values[2] > 0 and values[3] > 0)


def _raw_image_capability(state):
    """raw 图片能力：识别驱动 wire 形状（*_b64 且键名含 screenshot），只验证 PNG 头与尺寸。

    返回 (present, ok)：present=False 表示响应里没有任何图片字段（能力未知）；
    present=True 且 ok=False 表示有字段但不是有效 PNG。像素不保留、不打印。
    """
    if not isinstance(state, dict):
        return False, False
    keys = [k for k in state
            if isinstance(k, str) and k.endswith('_b64') and 'screenshot' in k]
    plain = [k for k in ('image_path', 'screenshot', 'image', 'raw_screenshot') if k in state]
    if not keys and not plain:
        return False, False          # 无任何图片字段 → 未知
    for key in keys:
        value = state.get(key)
        if not isinstance(value, str) or not value:
            continue
        try:
            import base64
            raw = base64.b64decode(value, validate=True)
        except Exception:
            continue
        if len(raw) < 24 or raw[:8] != b'\x89PNG\r\n\x1a\n':
            continue
        import struct
        width, height = struct.unpack('>II', raw[16:24])
        if width > 0 and height > 0:
            return True, True
    for key in plain:
        if state.get(key):
            return True, True        # 非 wire 形状但明确给了图片
    return True, False


def inspect_fixture(scenario, read):
    app, a_title, b_title = FIXTURES[scenario]
    # Coordinate mode also needs the WinForms A fixture for the same switching chain.
    injected = scenario == 'coordinate_injected'
    if a_title is None:
        a_app, a_title = 'acma-fx-a.exe', 'ACMA-NFX-A-68'
        a_windows = read('list_windows', {'app': a_app}).get('windows')
    else:
        a_app = app
        a_windows = None
    b_windows = read('list_windows', {'app': app}).get('windows')
    if not isinstance(b_windows, list) or (a_app != app and not isinstance(a_windows, list)):
        return {'ready': False, 'reason': 'window_inventory_unavailable'}
    a_row = None
    b_row = None
    for windows, title, expected_app in ((b_windows if a_app == app else a_windows, a_title, a_app),
                                         (b_windows, b_title, app)):
        if any(not isinstance(row, dict) for row in windows):
            return {'ready': False, 'reason': 'invalid_window_inventory'}
        row, error = _matching_window(windows, title, expected_app)
        if error:
            return {'ready': False, 'reason': error}
        if title == a_title:
            a_row = row
        if title == b_title:
            b_row = row
    identity = {key: row[key] for key in ('pid', 'window_id')}
    state = read('get_window_state', {
        **identity, 'include_screenshot': scenario in ('coordinate', 'coordinate_injected'),
        'tree_format': 'elements', 'max_elements': 160,
    })
    if a_row is not None and b_row is not None \
            and str(a_row.get('window_id')) == str(b_row.get('window_id')):
        return {'ready': False, 'reason': 'fixture_windows_not_distinct'}
    if not all(state.get(key) == value for key, value in identity.items()):
        return {'ready': False, 'reason': 'b_window_identity_unverified'}
    if state.get('window_title') != row['title']:
        return {'ready': False, 'reason': 'b_window_title_changed'}
    if state.get('error') or state.get('cached') or state.get('fresh') is False:
        return {'ready': False, 'reason': 'b_window_state_unusable'}
    raw_present, raw_ok = _raw_image_capability(state)
    buttons = [item for item in state.get('elements') or []
               if isinstance(item, dict)
               and item.get('role') == 'Button'
               and (item.get('label') or item.get('name')) == '点击我']
    if len(buttons) != 1 or buttons[0].get('enabled') is not True:
        return {'ready': False, 'reason': 'fixture_button_missing_duplicate_or_disabled'}
    button = buttons[0]
    if scenario == 'web' and not button.get('element_token'):
        return {'ready': False, 'reason': 'web_button_token_missing'}
    if scenario in ('coordinate', 'coordinate_injected'):
        if not _usable_frame(button.get('screenshot_frame')):
            return {'ready': False, 'reason': 'coordinate_button_screenshot_frame_missing'}
        if injected:
            if not button.get('element_token'):
                return {'ready': False, 'reason': 'injected_fixture_requires_raw_token'}
            if not _usable_frame(button.get('frame')):
                return {'ready': False, 'reason': 'injected_fixture_frame_missing'}
        elif button.get('element_token'):
            return {'ready': False, 'reason': 'coordinate_fixture_exposes_token'}
        if injected and not raw_ok:
            # 注入口径必须以**正面证明的图片能力**为前提；自然坐标沿用原契约。
            return {'ready': False, 'reason': 'coordinate_raw_screenshot_missing'}
    return {'ready': True, 'reason': 'observability_confirmed',
            'a_window': {'pid': a_row.get('pid'), 'window_id': a_row.get('window_id')}
            if a_row is not None else None,
            'b_window': {'pid': row.get('pid'), 'window_id': row.get('window_id')},
            'b_title': b_title,
            'injected': injected,
            'b_button': {'label': button.get('label') or button.get('name'),
                         'enabled': True, 'has_token': bool(button.get('element_token')),
                         'screenshot_frame': button.get('screenshot_frame'),
                         'frame': button.get('frame'),
                         'raw_screenshot': (None if not raw_present else raw_ok),
                         }}


ALLOWED_TOOLS = ("list_windows", "get_window_state")


def open_reader(connection_path=None, connect=None):
    """返回惰性连接的只读 Cua 读取器：仅允许 list_windows / get_window_state。

    连接在第一次调用时才建立；`connect` 可注入（离线测试用假实现）。
    """
    state = {}

    def _connect():
        if "read" not in state:
            if connect is not None:
                state["read"] = connect()
            else:
                from cua_remote import load_connection, request

                target = connection_path or (ROOT / "runtime" / "p1-connection" / "connection.json")
                config = load_connection(target)

                def read(tool, arguments):
                    if tool not in ALLOWED_TOOLS:
                        raise ValueError("tool_not_allowed:%s" % tool)
                    reply = request(config, "cua", tool, arguments=arguments)
                    if reply.get("exit_code") != 0:
                        return {}
                    data = json.loads(reply.get("stdout") or "{}")
                    return data if isinstance(data, dict) else {}

                state["read"] = read
        return state["read"]

    def read(tool, arguments):
        if tool not in ALLOWED_TOOLS:
            raise ValueError("tool_not_allowed:%s" % tool)
        return _connect()(tool, arguments)

    return read


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scenario', choices=FIXTURES)
    args = parser.parse_args()
    from cua_remote import load_connection, request
    from samg_acceptance_run import live_ready, live_status
    try:
        ready = live_ready()
        status = live_status()
        inflight = status.get('inflight') or {}
        if (ready.get('controller') != 'paused' or ready.get('worker_ready') is not True
                or (ready.get('model_loop') or {}).get('state') != 'free'
                or (status.get('acceptance') or {}).get('active') is not False
                or any(inflight.get(key) != 0 for key in ('actions', 'claimed', 'runs'))):
            result = {'ready': False, 'reason': 'console_not_idle'}
        else:
            result = inspect_fixture(args.scenario, open_reader())
    except Exception as error:
        result = {'ready': False, 'reason': f'probe_error:{type(error).__name__}'}
    print(json.dumps({'scenario': args.scenario, **result}, ensure_ascii=False))
    return 0 if result['ready'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
