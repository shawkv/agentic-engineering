import json
import subprocess
import sys
from pathlib import Path


def inspect_list(app: Path, items: list[str]) -> dict[str, object]:
    run = subprocess.run(
        [sys.executable, "-I", "-B", str(app), json.dumps(items)],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    result = json.loads(run.stdout)
    if not isinstance(result, dict) or not isinstance(result.get("retry"), bool):
        raise TypeError("Invalid application response")
    return result


def main() -> int:
    case = sys.argv[1]
    app = Path(sys.argv[2]) / "list_app.py"
    if case == "test_retry_on_empty":
        passed = inspect_list(app, []) == {"items": [], "retry": True}
    elif case == "test_populated_list_regression":
        items = ["second", "first"]
        passed = inspect_list(app, items) == {"items": items, "retry": False}
    else:
        return 2
    print(f"{'PASS' if passed else 'ASSERTION'} {case}")
    return 0 if passed else 10


if __name__ == "__main__":
    raise SystemExit(main())
