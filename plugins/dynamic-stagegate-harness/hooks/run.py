"""플러그인 hook 진입점. 프로젝트에 .gate/config.toml이 있을 때만 그 프로젝트의 엔진(.gate/gatekit)을 부른다.

설치하지 않은 프로젝트에서는 아무것도 하지 않는다. 검토자 프로세스(GATE_REVIEW)에서도 돌지 않는다.
"""
import os
import sys
from pathlib import Path

if os.environ.get("GATE_REVIEW"):
    sys.exit(0)
root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
if not (root / ".gate" / "config.toml").is_file() or not (root / ".gate" / "gatekit").is_dir():
    sys.exit(0)
if sys.argv[1] == "engine":  # 플러그인만 새로 받고 프로젝트의 엔진은 그대로면 갱신을 권한다. 예전 엔진에도 알리려고 엔진을 부르지 않는다
    import json
    import re

    def version(d):
        f = d / "gatekit" / "__init__.py"
        m = re.search(r'__version__ = "([\d.]+)"', f.read_text(encoding="utf-8")) if f.exists() else None
        return m.group(1) if m else "0"
    have, new = version(root / ".gate"), version(Path(__file__).resolve().parent.parent)
    if [int(x) for x in new.split(".")] > [int(x) for x in have.split(".")]:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": (
            f"[엔진 갱신 권장] 이 프로젝트의 stagegate 엔진은 {have}이고 설치된 플러그인은 {new}다. 사용자에게 알리고, 갱신하기로 "
            "하면 dynamic-stagegate-harness:setup skill의 갱신(update)을 따른다.")}}, ensure_ascii=False))
    sys.exit(0)
sys.dont_write_bytecode = True  # 프로젝트의 엔진 폴더에 __pycache__를 남기지 않는다
sys.path.insert(0, str(root / ".gate"))
from gatekit import hooks  # noqa: E402

if sys.argv[1] == "record" and not hasattr(hooks, "record"):  # setup update 전의 엔진은 record를 주입 hook으로 읽는다
    sys.exit(0)
hooks.main(sys.argv[1], root)
