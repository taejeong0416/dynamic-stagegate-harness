"""이 컴퓨터에 깔린 Claude Code와 Codex에 하네스 플러그인을 연결한다. 엔진(.gate)은 프로젝트에 하나고 두 도구가 함께 쓴다.

python -X utf8 connect.py                              도구마다 연결 상태만 본다
python -X utf8 connect.py --install [--source 저장소]   연결되지 않았거나 버전이 낮은 도구에 플러그인을 설치한다

--source는 GitHub 저장소(소유자/이름)나 받아 둔 저장소의 폴더다. 도구의 사용자 설정에 마켓플레이스와 플러그인이 더해진다.
Codex는 사용자가 /hooks에서 hook을 신뢰하기 전에는 hook을 돌리지 않으므로, 설치한 뒤 그 안내를 출력한다.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

NAME = "dynamic-stagegate-harness"
PLUGIN = f"{NAME}@{NAME}"
SOURCE = f"taejeong0416/{NAME}"
VERSION = json.loads((Path(__file__).resolve().parent.parent / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]


def number(v):
    return [int(x) for x in v.split(".")] if v and all(x.isdigit() for x in v.split(".")) else [0]


def claude_state():
    """(마켓플레이스가 있는가, 설치된 버전)"""
    d = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "plugins"

    def read(name):
        try:
            return json.loads((d / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    have = read("installed_plugins.json").get("plugins", {}).get(PLUGIN) or []
    return NAME in read("known_marketplaces.json"), max((x.get("version", "") for x in have), key=number, default="")


def codex_state():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        cfg = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    on = cfg.get("plugins", {}).get(PLUGIN, {}).get("enabled")
    have = [f.name for f in (home / "plugins" / "cache" / NAME / NAME).glob("*")] if on else []
    return NAME in cfg.get("marketplaces", {}), max(have, key=number, default="")


# 도구마다 상태를 읽는 함수, 마켓플레이스 갱신 명령, 새로 설치하는 명령, 새 버전으로 바꾸는 명령
TOOLS = {"claude": ("Claude Code", claude_state, "update", "install", "update"),
         "codex": ("Codex", codex_state, "upgrade", "add", "add")}


def call(cli, *args):
    r = subprocess.run([shutil.which(cli), "plugin", *args], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", stdin=subprocess.DEVNULL, timeout=300)
    if r.returncode != 0:
        sys.exit(f"{cli} plugin {' '.join(args)}가 실패했다:\n{(r.stdout + r.stderr).strip()[-800:]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--source", default=SOURCE)
    a = ap.parse_args()
    for cli, (title, state, refresh, install, update) in TOOLS.items():
        if not shutil.which(cli):
            print(f"{title}: 이 컴퓨터에 없음")
            continue
        market, have = state()
        if have and number(have) >= number(VERSION):
            print(f"{title}: 연결됨({have})")
            continue
        if not a.install:
            print(f"{title}: " + (f"버전이 낮음({have}, 새 버전 {VERSION})" if have else "연결 안 됨"))
            continue
        call(cli, "marketplace", *((refresh, NAME) if market else ("add", a.source)))
        call(cli, update if have else install, PLUGIN)
        now = state()[1]
        print(f"{title}: 연결함({now or '버전을 읽지 못함'})" + (
            f". 받은 버전이 {VERSION}보다 낮다. 저장소에 새 버전이 올라갔는지 본다" if number(now) < number(VERSION) else ""))
        if cli == "codex":
            print("  Codex를 새로 열고 /hooks에서 이 플러그인의 hook을 확인하고 신뢰해야 검사가 돈다. 플러그인을 갱신한 뒤에도 다시 한다.")


if __name__ == "__main__":
    main()
