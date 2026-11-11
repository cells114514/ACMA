"""Double-click entry for the local ACMA viewer (no task runs on the host)."""
from pathlib import Path
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'src'))
log_dir = root / 'runtime' / 'p1-control'
log_dir.mkdir(parents=True, exist_ok=True)
if sys.stderr is None:
    sys.stderr = open(log_dir / 'viewer.stderr.txt', 'a', encoding='utf-8')
if sys.stdout is None:
    sys.stdout = open(log_dir / 'viewer.stdout.txt', 'a', encoding='utf-8')
from acma.viewer import main
main()
