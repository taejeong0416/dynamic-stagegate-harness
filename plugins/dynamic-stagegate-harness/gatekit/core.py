"""설정, 구조 버전, 상태 파일, 계획 파일 파싱, git 도우미.

이 패키지는 프로젝트의 .gate/gatekit/에 복사되어 돈다. 프로젝트 루트는 .gate/의 부모다.
구조(종류, 상태, 절, 조건부 경로)는 .gate/config.toml에 있고 version으로 센다. 바뀔 때마다 앞 버전은
.gate/history/v<N>.toml에 남고, 계획은 시작할 때의 버전을 끝까지 쓴다.
"""
import fnmatch
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import time
import tokenize
import tomllib
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GATE_DIR = ROOT / ".gate"
CLOSED = ("DONE", "ABANDONED")

DEFAULTS = {
    "plans_dir": "plans",
    "state_file": ".gate/state.json",
    # 여러 사람이 함께 쓰는 저장소. 계획마다 상태를 .gate/plans/<번호>.json에 두고 git으로 추적하며, 내가 시작한 계획만 내 계획으로 본다
    "shared": False,
    "plan_prefix": "P",
    "code": [],
    "tracked": [],
    "harness": [".gate/gatekit/", ".gate/gate.py", ".gate/config.toml", ".gate/history/", ".gate/library/",
                ".gate/parts/", ".gate/local.toml", ".gate/parts.lock", ".gate/GATE.md", ".githooks/"],
    # 에이전트가 편집 도구나 셸로 직접 쓰지 못하는 파일. 구조는 제안서와 gate adopt로만 바꾼다
    "protected": [".gate/config.toml", ".gate/history/", ".gate/gatekit/", ".gate/gate.py", ".gate/parts/",
                  ".gate/local.toml", ".gate/parts.lock", ".gate/state-archive.jsonl", ".gate/scorecard.json",
                  ".githooks/"],
    "harness_prefix": "harness:",
    "max_visits": 3,
    # 같은 상태의 검토가 연달아 이만큼 FAIL하면 next가 구조 점검을 지시하고 SessionStart도 점검을 권한다. 0이면 끈다
    "review_fail_cap": 3,
    "files_section": "변경 파일",
    # files_section에 `폴더/*.확장자`로 묶어 적을 수 있는 확장자. diff로 읽을 수 없는 바이너리 파일만 두고, 코드 파일은 하나씩 적는다
    "bundle": [".aac", ".avif", ".flac", ".gif", ".ico", ".jpeg", ".jpg", ".m4a", ".mov", ".mp3", ".mp4", ".ogg", ".otf",
               ".pdf", ".png", ".ttf", ".wav", ".webm", ".webp", ".woff", ".woff2"],
    "unreviewed": [],
    # 상태 중간의 메모를 적는 절. status와 SessionStart가 할 일과 함께 보이고, next가 상태를 넘길 때 비운다
    "memo_section": "",
    # 구조 변경(adopt) 승인 방식. auto는 check-proposal(lint, 재생, 검토자)을 통과하면 에이전트가 바로 적용하고,
    # user는 사용자가 이번 턴에 승인한 문장을 --approved로 받아야 적용한다
    "approval": "auto",
    "stop_states": [],
    "decisions_file": "",
    "status_file": "",
    "status_sections": [],
    "pre_commit": [],
    "test": "",
    # 계획의 코드 파일이 영향을 주는 테스트만 돌리는 명령. {files}는 계획의 코드 파일로 바뀐다
    "affected": "",
    # 테스트 파일 패턴. test_edits 검사와 먼저 실패한 테스트 기록이 쓴다
    "tests": [],
    # 하네스 점검 권장 기준. 근거 없이 정한 값
    "review_every_plans": 5,
    "review_every_events": 10,
}


def parse_config(text):
    raw = tomllib.loads(text)
    return {"version": raw.get("version", 1), "project": DEFAULTS | raw.get("project", {}),
            "kinds": raw.get("kinds", {}), "states": raw.get("states", {}), "sections": raw.get("sections", {}),
            "stages": raw.get("stages", []), "remote": raw.get("remote", {}),
            "review": {"context_full": 6000} | raw.get("review", {}), "records": raw.get("records", {}),
            "guard": raw.get("guard", [])}


CFG = parse_config((GATE_DIR / "config.toml").read_text(encoding="utf-8"))
# 지금 구조의 [project]. 계획마다 다를 수 있는 값(code, tests, files_section, max_visits, stop_states, test, affected,
# unreviewed)은 계획 판단에서 cfg_for(p)로 읽고, P는 저장소 전체에 하나뿐인 값(plans_dir, state_file, plan_prefix,
# harness, protected, harness_prefix, tracked, pre_commit, status와 decisions 파일, 점검 권장 기준)과 계획이 없는
# 판단에만 쓴다
P = CFG["project"]
_versions = {CFG["version"]: CFG}


def engine_version():
    """엔진(gatekit/*.py) 내용의 해시. 계획을 시작할 때 남겨, 엔진이 바뀐 진행 중 계획을 알린다"""
    h = hashlib.sha256()
    for f in sorted(Path(__file__).parent.glob("*.py")):
        h.update(f.name.encode() + b"\0" + f.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:12]


ENGINE = engine_version()


def cfg_for(p=None):
    """계획이 시작할 때의 구조. 계획이 없으면 지금 구조"""
    v = (p or {}).get("version", CFG["version"])
    if v not in _versions:
        f = GATE_DIR / "history" / f"v{v}.toml"
        _versions[v] = parse_config(f.read_text(encoding="utf-8")) if f.exists() else CFG
    return _versions[v]


def kind_states(cfg, kind):
    return cfg["kinds"][kind]["states"]


def template_text(cfg, kind):
    """종류의 계획 틀. 머리 bullet 뒤에, 종류의 상태들이 쓰는 절을 상태 순서대로 한 번씩 놓는다"""
    k = cfg["kinds"][kind]
    names = []
    for s in k["states"]:
        for sec in cfg["states"][s].get("sections", []):
            if sec not in names:
                names.append(sec)
    for sec in k.get("extra_sections", []):
        if sec not in names:
            names.append(sec)
    out = ["# P000 제목", "", "- 종류:", "- 선택:", "- 이어진 계획:", "- 기능:", ""]
    for sec in names:
        b = cfg["sections"].get(sec, {}).get("body", "").strip("\n")
        out += [f"## {sec}", ""] + ([b, ""] if b else [])
    return "\n".join(out)


# 조건부 경로

def cond_holds(cond, p, s, cfg):
    """상태에 들를지 정하는 조건. 키를 모두 만족해야 한다.
    option: start --with로 켠 선택, changed: 계획 시작 뒤 바뀐 파일 가운데 계획 파일이 이름을 든 것이 패턴에 맞음(작업 트리
    포함. 같이 도는 다른 계획의 파일로 조건이 맞던 일이 있었다, 대회 1118a83),
    max_files: 계획이 적은 코드 파일 수가 n 이하, not: 아래 조건의 부정, any: 아래 조건 중 하나"""
    for key, v in cond.items():
        if key == "option":
            ok = v in p.get("options", [])
        elif key == "changed":
            since = p.get("entered", {}).get("_start", {}).get("commit") or head()
            files = changed_since(since) | {x for _, x in dirty()}
            text = "\n".join(line for lines in s.values() for line in lines)
            ok = any(match(f, v) and (f in text or listed(f, plan_bundles(s, cfg))) for f in files)
        elif key == "max_files":
            ok = len(plan_entries(s, cfg)) <= v  # 묶음은 한 행을 하나로 센다
        elif key == "not":
            ok = not cond_holds(v, p, s, cfg)
        elif key == "any":
            ok = any(cond_holds(c, p, s, cfg) for c in v)
        else:
            raise SystemExit(f"config.toml: 알 수 없는 조건 키 '{key}'")
        if not ok:
            return False
    return True


def next_state(cfg, p, s, after):
    """after 다음에 들를 상태. 조건이 맞지 않는 상태는 건너뛴다. (상태, 건너뛴 상태 목록)"""
    order = kind_states(cfg, p["kind"])
    when = cfg["kinds"][p["kind"]].get("when", {})
    skipped = []
    for st in order[order.index(after) + 1 if after else 0:]:
        if st in when and not cond_holds(when[st], p, s, cfg):
            skipped.append(st)
            continue
        return st, skipped
    return "DONE", skipped


# 이벤트 기록(하네스 점검 자료). git 폴더에 두어 커밋되지 않는다

def log_event(kind, reason, **extra):
    try:
        with open(git_path("gate-events.jsonl"), "a", encoding="utf-8") as f:
            # v와 engine은 막힌 뒤 구조나 엔진이 바뀌었는지 가리는 데 쓴다(score.verdicts)
            f.write(json.dumps({"at": now(), "ts": time.time(), "kind": kind, "reason": reason[:200],
                                "v": CFG["version"], "engine": ENGINE, **extra}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_events(since=0):
    f = git_path("gate-events.jsonl")
    if not f.exists():
        return []
    out = []
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("ts", 0) >= since:
            out.append(e)
    return out


STATE = ROOT / P["state_file"]
PLANS = ROOT / P["plans_dir"]


def match(path, globs):
    """fnmatch의 *는 /도 넘는다. /로 끝나는 패턴은 그 폴더 아래 전부"""
    return any(path.startswith(g) if g.endswith("/") else fnmatch.fnmatch(path, g) for g in globs)


def is_harness(path):
    return match(path, P["harness"])  # 구조 파일 목록은 지금 구조를 따른다


def is_code(path, cfg=None):
    """cfg(계획의 구조 버전, 없으면 지금 구조)의 code 패턴에 맞는 하네스 밖 파일"""
    return match(path, (cfg or CFG)["project"]["code"]) and not is_harness(path)


def is_protected(path):
    return match(path, P["protected"])


def is_test(path, cfg=None):
    return match(path, (cfg or CFG)["project"]["tests"])


def open_cfgs(flow):
    """지금 구조와 진행 중인 계획들의 구조 버전. 여러 계획을 합치는 판단(guard, stop)은 이 가운데 하나라도 코드로
    보면 코드로 본다. 버전이 바뀐 뒤에도 앞 버전 계획의 코드 파일이 검사 밖으로 빠지지 않게 하기 위해서다"""
    out = {CFG["version"]: CFG}
    for p in (flow or {}).get("plans", {}).values():
        if p["state"] not in CLOSED:
            c = cfg_for(p)
            out.setdefault(c["version"], c)
    return list(out.values())


def is_code_any(path, flow):
    return any(is_code(path, c) for c in open_cfgs(flow))


# git

def git(*args):
    return subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8").stdout


def head():
    return git("rev-parse", "--short", "HEAD").strip()


def tracked(path):
    """git이 추적하는 파일인가. 상태 파일을 .gitignore에 넣은 프로젝트는 상태 파일을 커밋하지 않는다"""
    return bool(git("ls-files", "--", path).strip())


def ignored(path):
    """.gitignore에 걸리는 파일인가. 아직 추적하지 않는 새 파일도 가린다"""
    return bool(git("check-ignore", "--", path).strip())


def changed_since(commit, *paths):
    out = git("diff", "--name-only", f"{commit}..HEAD", "--", *paths)
    return set(out.splitlines())


def dirty(*paths):
    """커밋하지 않은 변경. (상태, 경로) 목록"""
    out = []
    for line in git("status", "--porcelain", "--untracked-files=all", "--", *paths).splitlines():
        if len(line) > 3:
            out.append((line[:2], line[3:].split(" -> ")[-1].strip('"')))
    return out


def dirty_code(cfg=None, flow=None):
    """커밋하지 않은 코드 변경. flow를 주면 진행 중인 계획들의 구조 버전 중 하나라도 코드로 보는 파일"""
    if flow is not None:
        return [x for x in dirty() if is_code_any(x[1], flow)]
    return [x for x in dirty() if is_code(x[1], cfg)]


def git_path(name):
    return ROOT / git("rev-parse", "--git-path", name).strip()


# 상태 파일

PLAN_STATE = GATE_DIR / "plans"


def me():
    """계획의 주인을 가리는 이름. git 커밋의 이메일을 쓴다"""
    return git("config", "user.email").strip()


def plan_states():
    """.gate/plans의 계획 상태. 번호 → 계획 기록"""
    return {f.stem: json.loads(f.read_text(encoding="utf-8")) for f in sorted(PLAN_STATE.glob("*.json"))}


def state_path(pid):
    """계획의 상태가 적힌 파일"""
    return f"{PLAN_STATE.relative_to(ROOT).as_posix()}/{pid}.json" if P["shared"] else P["state_file"]


def load():
    """flow["plans"]에는 내 계획만 넣는다. 동료의 계획에 적힌 파일이 내 편집과 커밋에 열리지 않게 하기 위해서다.
    shared를 켜거나 끈 뒤 첫 save가 계획을 옮기도록 두 곳을 모두 읽는다"""
    flow = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"stage": None, "plans": {}}
    if PLAN_STATE.is_dir():
        mine = me()
        flow["plans"] |= {pid: p for pid, p in plan_states().items() if p.get("owner", mine) == mine}
    return flow


def write_json(path, obj):
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def save(flow):
    if P["shared"]:
        mine = me()
        PLAN_STATE.mkdir(exist_ok=True)
        for pid, p in flow["plans"].items():
            p.setdefault("owner", mine)
            write_json(PLAN_STATE / f"{pid}.json", p)
        write_json(STATE, flow | {"plans": {}, "me": mine})  # me는 git을 부르지 않는 statusline이 읽는다
        return
    write_json(STATE, flow)
    if PLAN_STATE.is_dir():  # shared를 끄면 내 계획만 상태 파일로 돌아온다
        mine = me()
        for pid, p in plan_states().items():
            if p.get("owner", mine) == mine:
                (PLAN_STATE / f"{pid}.json").unlink()


def now():
    return datetime.now().strftime("%Y-%m-%dT%H:%M")


def muted(flow, what):
    """사용자와 정한 결정으로 기한까지 끈 알림인가(gate mute). what은 stage(단계 전환 검토)나 records(기록 정리 권장)"""
    m = (flow or {}).get("mute", {}).get(what)
    return bool(m) and date.today().isoformat() <= m["until"]


def delegated(flow, quote):
    """quote가 기한 안의 위임 문장인가(gate delegate). 사용자가 남은 기간의 판단을 맡긴 문장이다"""
    d = (flow or {}).get("delegate")
    return bool(d) and bool(quote) and d["quote"] == quote and date.today().isoformat() <= d["until"]


def first(p, state):
    """그 상태에 처음 들어간 기록. back으로 다시 들어와도 검사 범위를 처음부터 잡는다"""
    return p.get("first", {}).get(state, p["entered"][state])


def state_def(p):
    return cfg_for(p)["states"].get(p["state"], {})


def code_open(flow):
    return any(state_def(p).get("code") for p in flow["plans"].values() if p["state"] not in CLOSED)


def tests_only(flow, path):
    """코드 상태인 계획이 모두 테스트만 쓰는 상태(edit = "tests")이고 path가 테스트 파일이 아니면 막는 이유"""
    plans = {pid: p for pid, p in flow["plans"].items() if p["state"] not in CLOSED and state_def(p).get("code")}
    if not plans or any(is_test(path, cfg_for(p)) or state_def(p).get("edit") != "tests" for p in plans.values()):
        return None
    where = ", ".join(f"{pid} {p['state']}" for pid, p in plans.items())
    return (f"코드를 고치는 계획이 테스트만 쓰는 상태({where})라 테스트 파일이 아닌 {path}를 막았다. "
            "구현 코드는 next로 다음 상태에 간 뒤에 쓴다.")


def open_files(flow):
    """코드 편집이 열린 파일과 묶음: 코드 상태인 계획의 files_section에 적은 것(pre-commit과 같은 기준). listed로 견준다"""
    out = set()
    for p in flow["plans"].values():
        if p["state"] not in CLOSED and state_def(p).get("code"):
            out |= set(plan_entries(sections(plan_text(p)), cfg_for(p)))
    return out


def run_open(flow):
    return any(state_def(p).get("run") and p.get("run") for p in flow["plans"].values() if p["state"] not in CLOSED)


def exec_open(flow):
    """ssh로 저장소 코드를 그 자리에서 돌려도 되는가: gate run 기록이 있는 실행 상태나, 계획 구조 버전의
    [remote] exec_states에 있는 상태"""
    return run_open(flow) or any(p["state"] in cfg_for(p)["remote"].get("exec_states", [])
                                 for p in flow["plans"].values() if p["state"] not in CLOSED)


def sample_open(cmd, flow):
    """표본 실행이라 ssh 실행을 열어도 되는가: [remote] sample_states 상태의 계획이 있고, 명령에 sample_pattern에
    맞는 경로가 있다. 표본을 돌리라는 상태에서 서버 실행이 막혀 우회 경로를 찾게 된 일이 있었다(대회 2026-11-18 P039)"""
    for p in flow["plans"].values():
        r = cfg_for(p)["remote"]
        if (p["state"] not in CLOSED and p["state"] in r.get("sample_states", []) and r.get("sample_pattern")
                and re.search(r["sample_pattern"], cmd)):
            return True
    return False


# 계획 파일

def sections(text):
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^## (.+)", line)
        if m:
            cur = m.group(1).strip()
            out.setdefault(cur, [])
        elif cur:
            out[cur].append(line)
    return out


def headings(text):
    return [m.group(1).strip() for m in re.finditer(r"^## (.+)$", text, re.M)]


def tables(lines):
    """절 안의 표들. 표마다 데이터 행의 칸 목록"""
    out, cur = [], None
    for line in list(lines) + [""]:
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cur is None:
                cur = []
            elif not all(re.fullmatch(r":?-+:?", c) for c in cells):
                cur.append(cells)
        elif cur is not None:
            out.append(cur)
            cur = None
    return out


def bullets(lines):
    out = {}
    for line in lines:
        m = re.match(r"^- ([^:]+):\s*(.*)", line)
        if m:
            out[m.group(1).strip()] = m.group(2).strip()
    return out


def filled(rows):
    return [r for r in rows if r and all(r)]


def body(lines):
    """주석과 빈 줄을 뺀 내용"""
    text = re.sub(r"<!--.*?-->", "", "\n".join(lines), flags=re.S)
    return [l for l in text.splitlines() if l.strip()]


def structure_problems(p, text):
    """절 제목이 틀과 같은 순서로 한 번씩 있고, 틀의 bullet 항목이 모두 있는지"""
    tpl = template_text(cfg_for(p), p["kind"])
    want, got = headings(tpl), headings(text)
    miss = []
    if got != want:
        miss.append(f"절 제목이 틀과 다르다(중복, 순서, 누락). 틀: {', '.join(want)}")
    ts, ss = sections(tpl), sections(text)
    for sec, lines in ts.items():
        for k in bullets(lines):
            if sec != cfg_for(p)["project"]["memo_section"] and k not in bullets(ss.get(sec, [])):
                miss.append(f"'{sec}' 절의 '{k}' 항목이 없다")
    return miss


def swap_section(text, sec, new):
    """절 하나의 내용을 new로 바꾼 글"""
    return re.sub(rf"(^## {re.escape(sec)}[ \t]*\n).*?(?=^## |\Z)", lambda m: m.group(1) + new, text, count=1, flags=re.S | re.M)


def memo_lines(p):
    """진행 메모 절에 적은 줄. 값이 없는 항목은 뺀다"""
    sec = cfg_for(p)["project"]["memo_section"]
    lines = body(sections(plan_text(p)).get(sec, [])) if sec and (ROOT / p["plan"]).exists() else []
    return [x for i, x in enumerate(lines) if not re.fullmatch(r"- [^:]+:\s*", x) or lines[i + 1:i + 2] and lines[i + 1][:1].isspace()]


def clear_memo(p):
    """진행 메모 절을 틀로 되돌린다. 줄바꿈 문자는 파일에 있던 것을 쓴다"""
    if not memo_lines(p):
        return
    cfg, f = cfg_for(p), ROOT / p["plan"]
    sec, crlf = cfg["project"]["memo_section"], b"\r\n" in f.read_bytes()
    empty = cfg["sections"].get(sec, {}).get("body", "").strip("\n")
    text = swap_section(plan_text(p), sec, f"\n{empty}\n\n" if empty else "\n").rstrip("\n") + "\n"
    f.write_text(text, encoding="utf-8", newline="\r\n" if crlf else "\n")


def locked_sections(cfg):
    """판정 경계 절: 구조의 unchanged 검사가 고정하는 절. 결과를 보기 전에 정해 두는 내용이다"""
    out = set()
    for st in cfg["states"].values():
        for c in st.get("checks", []):
            if c.get("check") == "unchanged":
                out |= set(c.get("sections") or ([c["section"]] if c.get("section") else
                                                 cfg["states"].get(c.get("state"), {}).get("sections", [])))
    return out


def unreviewed_parts(names):
    """unreviewed 항목을 (절 전체, 절마다 bullet 항목, 절마다 표 칸 번호)로 나눈다. "절"은 절 전체, "절: 항목"은 그 절의
    "- 항목:" 줄, "절[n]"은 그 절 표의 n번째 칸(1부터)이다. 표본 실행 뒤 다시 고치는 예상 시간 줄, 구현하며 이름이 바뀌는
    함수 칸처럼 검토 뒤에 고쳐도 판단이 바뀌지 않는 부분만 둔다"""
    whole, items, cols = set(), {}, {}
    for n in names:
        m = re.fullmatch(r"(.+?)\[(\d+)\]", n)
        if m:
            cols.setdefault(m.group(1).strip(), set()).add(int(m.group(2)))  # split("|")의 0번은 첫 | 앞 빈 칸이다
        elif ": " in n:
            sec, item = n.split(": ", 1)
            items.setdefault(sec.strip(), []).append(item.strip())
        else:
            whole.add(n)
    return whole, items, cols


def plan_hash(text, cfg):
    """검토한 내용의 해시. 검토 뒤에 채우는 절(계획이 쓰는 구조 버전의 unreviewed)을 뺀다. 판정 경계 절은 그대로 묶고,
    나머지 절은 숫자를 지운 뒤 묶어서 실측해 적은 숫자(묶음 수, 메모리) 하나 바뀐 것으로 재검토가 걸리지 않게 한다.
    영문자 바로 뒤의 숫자(E085, P001 같은 번호)는 지우지 않는다"""
    locked = locked_sections(cfg)
    whole, items, cols = unreviewed_parts(cfg["project"]["unreviewed"])
    parts = [text.split("\n## ")[0]]
    for name, lines in sections(text).items():
        if name not in whole:
            lines = [x for x in lines if not any(x.startswith(f"- {k}:") for k in items.get(name, ()))]
            if name in cols:
                lines = ["|".join(c for i, c in enumerate(x.split("|")) if i not in cols[name]) if x.startswith("|") else x
                         for x in lines]
            b = "\n".join(lines)
            parts.append(name + "\n" + (b if name in locked else re.sub(r"(?<![A-Za-z_\d])\d[\d,.]*", "#", b)))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def snapshot(s):
    """절마다, bullet 항목마다 내용 해시. 상태를 넘길 때 남겨 두고 뒤 상태에서 바뀌었는지 본다"""
    def h(text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    out = {}
    for name, lines in s.items():
        out[name] = h("\n".join(l.rstrip() for l in body(lines)))
        for k, v in bullets(lines).items():
            out[f"{name}: {k}"] = h(v)
    return out


def plan_text(p):
    return (ROOT / p["plan"]).read_text(encoding="utf-8")


# 괄호와 대괄호는 app/(tabs)/[id].tsx처럼 안이 영문이고 바로 뒤에 경로가 이어질 때만 경로로 읽는다. a.py(새 파일)은 a.py다
PATH_PART = (r"\[{1,2}[A-Za-z0-9_.@+-]+\]{1,2}(?=[A-Za-z0-9_.@(\[/*-])"
             r"|\([A-Za-z0-9_.@+-]*\)(?=[A-Za-z0-9_.@(\[/*-])")
PATH_TOKEN = re.compile(rf"(?:[\w.@+$/-]|{PATH_PART})+")
GLOB_TOKEN = re.compile(rf"(?:[\w.@+$/*-]|{PATH_PART})+")


def files_text(s, cfg=None):
    """files_section 절에서 고칠 파일을 적은 부분. 표가 있으면 머리 행 이름에 '파일'이 든 첫 칸(없으면 첫 칸)만 본다.
    설명 칸이나 조건 칸에 적은 경로를 고칠 파일로 치지 않기 위해서다"""
    lines = s.get((cfg or CFG)["project"]["files_section"], [])
    heads = [[c.strip() for c in x.strip().strip("|").split("|")] for i, x in enumerate(lines)
             if x.startswith("|") and (i == 0 or not lines[i - 1].startswith("|"))]
    cells = []
    for head, t in zip(heads, tables(lines)):
        col = next((i for i, h in enumerate(head) if "파일" in h), 0)
        cells += [r[col] for r in t if len(r) > col]
    return ("\n".join(cells) if cells else "\n".join(lines)).replace("`", " ")


def plan_files(s, cfg=None):
    """계획이 고치겠다고 적은 코드 파일(계획 구조 버전의 files_section 절 경로 중 code 패턴에 맞는 것)"""
    return sorted({t for t in PATH_TOKEN.findall(files_text(s, cfg)) if is_code(t, cfg)})


def is_bundle(t, cfg=None):
    """`폴더/*.확장자` 꼴이고 확장자가 [project] bundle에 있는 묶음인가"""
    folder, _, name = t.rpartition("/")
    return bool(folder) and "*" not in folder and name[:1] == "*" and name[1:].lower() in (cfg or CFG)["project"]["bundle"]


def plan_bundles(s, cfg=None):
    """files_section에 `폴더/*.확장자`로 적은 묶음"""
    return sorted({t for t in GLOB_TOKEN.findall(files_text(s, cfg)) if is_code(t, cfg) and is_bundle(t, cfg)})


def plan_entries(s, cfg=None):
    """계획이 고치겠다고 적은 파일과 묶음. 경로가 드는지는 listed로, git에 넘길 때는 pathspecs로 바꿔 쓴다"""
    return plan_files(s, cfg) + plan_bundles(s, cfg)


def listed(path, entries):
    """path가 적은 파일이거나 적은 묶음에 드는가. 묶음은 그 폴더 바로 아래의 파일만 연다"""
    folder, _, name = path.rpartition("/")
    return path in entries or any("*" in e and e.rpartition("/")[0] == folder
                                  and name.lower().endswith(e.rpartition("*")[2].lower()) for e in entries)


def pathspecs(entries):
    return [f":(glob){e}" if "*" in e else e for e in entries]


def plan_globs(s, cfg=None):
    """files_section에 묶어 적었지만 편집과 커밋이 열리지 않는 코드 경로: bundle이 아닌 * 경로와 폴더만 적은 칸"""
    text = files_text(s, cfg)
    folders = {x.strip() for x in text.splitlines() if x.strip().endswith("/") and GLOB_TOKEN.fullmatch(x.strip())}
    globs = {t for t in GLOB_TOKEN.findall(text) if "*" in t and not is_bundle(t, cfg)}
    return sorted(t for t in globs | folders if is_code(t, cfg))


# 코드 속 숫자

def numbers_in(line, path):
    """한 줄의 숫자 토큰(주석과 문자열 제외). .py는 tokenize, 나머지는 문자열과 주석을 지운 뒤 정규식"""
    if path.endswith(".py"):
        out = []
        try:
            for tok in tokenize.generate_tokens(io.StringIO(line + "\n").readline):
                if tok.type == tokenize.NUMBER:
                    out.append(tok.string)
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
        return out
    line = re.sub(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`[^`]*`", "", line)
    line = re.split(r"//|#|--", line)[0]
    return re.findall(r"(?<![\w.])(?:\d[\d_]*\.?\d*(?:[eE][-+]?\d+)?|\.\d+)(?![\w.])", line)


def num_value(s):
    try:
        return float(s.replace("_", ""))
    except ValueError:
        try:
            return float(int(s.replace("_", ""), 0))
        except ValueError:
            return None


def code_numbers(src):
    """.py 파일 전체를 tokenize로 읽어 줄 번호마다 숫자 토큰. 여러 줄 문자열과 주석 속 숫자는 토큰이 아니라 빠지고,
    subscript 첨자(argv[4], x[:2])도 값이 아니라서 뺀다. 토큰으로 읽지 못하면 None"""
    out = {}
    skip = (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT)
    try:
        toks = [t for t in tokenize.generate_tokens(io.StringIO(src).readline) if t.type not in skip]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    for i, t in enumerate(toks):
        if t.type != tokenize.NUMBER:
            continue
        prev, prev2 = (toks[i - 1].string if i else ""), (toks[i - 2] if i > 1 else None)
        if prev in ("[", ":") and prev2 is not None and (prev2.type == tokenize.NAME or prev2.string in (")", "]", "[")):
            continue
        out.setdefault(t.start[0], []).append(t.string)
    return out


def new_numbers(commit, files):
    """commit 뒤 커밋에서 files에 새로 들어간 숫자(0과 1 제외). .py는 HEAD의 파일 전체를 토큰으로 읽어 diff에 더해진
    줄의 숫자만 세고, 토큰으로 읽지 못하거나 다른 언어면 줄마다 본다"""
    found = {}
    if not files:
        return found
    path, nums, ln = None, None, 0
    for line in git("diff", "-U0", f"{commit}..HEAD", "--", *files).splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line != "+++ /dev/null" else None
            nums = code_numbers(git("show", f"HEAD:{path}")) if path and path.endswith(".py") else None
            continue
        if line.startswith("@@"):
            ln = int(re.search(r"\+(\d+)", line).group(1))
            continue
        if path is None or not line.startswith("+"):
            continue
        cand = nums.get(ln, []) if nums is not None else numbers_in(line[1:], path)
        ln += 1
        for n in cand:
            if num_value(n) not in (0.0, 1.0):
                found.setdefault(n, f"{path}: {line[1:].strip()[:80]}")
    return found


# 결과 파일

# 경로 후보: 구분 문자(공백, 쉼표, 괄호, 따옴표) 사이의 토큰. 바로 뒤에 <이름>이나 {k} 같은 틀 문자가 붙은 경로는
# 실제 파일 이름이 아니라서 고르지 않는다. 끝의 마침표와 쌍점은 문장 부호로 본다
SEP = r"\s,;()\[\]`'\""
RESULT_TOKEN = re.compile(rf"(?<![^{SEP}])([^{SEP}<>{{}}]*[^{SEP}<>{{}}.:])(?=[.:]*(?:[{SEP}]|$))")


def result_paths(text):
    """결과 파일 칸에서 경로만 고른다. /가 들었거나 확장자가 있는 토큰이 경로다"""
    return [x for x in RESULT_TOKEN.findall(text) if "/" in x or re.search(r"\.\w+$", x)]


def result_status(paths, since):
    """결과 파일마다 없거나 since(epoch)보다 오래됐으면 이유. [remote]가 있으면 로컬에 없는 경로를 ssh로 본다"""
    out, remote = [], []
    for x in paths:
        if (ROOT / x).exists():
            if (ROOT / x).stat().st_mtime < since:
                out.append(f"결과 파일이 상태 진입 시각보다 오래됐다: {x}")
        elif CFG["remote"].get("host"):
            remote.append(x)
        else:
            out.append(f"결과 파일이 없다: {x}")
    if remote:
        r = CFG["remote"]
        script = (f"cd {r.get('dir', '~')} && for p in {' '.join(map(shlex.quote, remote))}; do "
                  f't=$(stat -c %Y "$p" 2>/dev/null) || {{ echo MISSING "$p"; continue; }}; '
                  f'[ $t -ge {int(since)} ] || echo OLD "$p"; done')
        port = ["-p", str(r["port"])] if r.get("port") else []
        try:
            res = subprocess.run(["ssh", *port, "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", r["host"], script],
                                 capture_output=True, text=True, encoding="utf-8", timeout=30)
            if res.returncode != 0:
                return out + [f"(서버 확인 실패: {res.stderr.strip()[:100]})"]
            for line in res.stdout.splitlines():
                kind, _, x = line.partition(" ")
                out.append(f"결과 파일이 없다: {x}" if kind == "MISSING" else f"결과 파일이 상태 진입 시각보다 오래됐다: {x}")
        except Exception as e:
            out.append(f"(서버 확인 실패: {e!r})")
    return out


# 서버 실행 감지

CMD_AT = r"(?:^|[;&|(]\s*|\b(?:timeout\s+\S+|nohup|setsid)\s+)"
# 작업을 띄우는 경우만 센다. ssh 자체의 -f(원격 명령 따옴표 앞), nohup, setsid, tmux new/send-keys, screen -d.
# tmux ls, tail -f 같은 확인 명령은 세지 않는다
LAUNCH = re.compile(CMD_AT + r"ssh\b(?:[^\n\"']*?\s-[a-zA-Z]*f[a-zA-Z]*\b|[^\n]*?(?:\bnohup\b|\bsetsid\b"
                    r"|\btmux\s+(?:-\S+\s+)*(?:new|new-session|send-keys|send)\b|\bscreen\s+-\S*d))", re.M)
UPLOAD = re.compile(CMD_AT + r"(scp|rsync)\b", re.M)
# 띄우지 않고 그 자리에서 서버의 코드를 돌리는 ssh. 해석기 이름은 명령 자리만 본다(chain_lib.sh의 sh를 빼기 위해서다).
# 해석기 옵션(-X utf8, -u) 뒤의 파일이나 -m 모듈을 잡고, 저장소 코드인지는 remote_exec_paths가 code 패턴으로 가린다
REMOTE_EXEC = re.compile(r"(?<![\w./-])(?:python3?|py|torchrun|node|bash|sh|Rscript)(?:\s+-(?!m\s)\S*(?:\s+utf8)?)*\s+"
                         r"(?:-m\s+([\w.]+)|(?:\./)?([\w./-]+\.\w+))")
SSH_AT = re.compile(CMD_AT + r"ssh\b[^\n]*", re.M)


def remote_exec_paths(cmd, flow=None):
    """명령 자리의 ssh가 돌리는 저장소 코드 파일. -m 모듈은 a/b.py로 바꿔 code 패턴에 맞춘다"""
    out = []
    for m in SSH_AT.finditer(cmd):
        for mod, path in REMOTE_EXEC.findall(m.group(0)):
            f = mod.replace(".", "/") + ".py" if mod else path
            if is_code_any(f, flow):
                out.append(f)
    return out


def remote_on():
    return bool(CFG["remote"].get("host"))  # 서버 주소는 저장소에 하나라 지금 구조를 따른다


class Lock:
    """상태 파일을 쓰는 명령이 겹치지 않게 한다. 운영체제의 파일 잠금이라 명령이 중간에 꺼지면 바로 풀린다.
    gate.lock 파일은 지우지 않으며, 파일이 있는 것만으로는 잠긴 것이 아니다"""

    def __enter__(self):
        self.file = open(git_path("gate.lock"), "a")
        try:
            if os.name == "nt":
                import msvcrt
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise SystemExit("다른 gate 명령이 진행 중이다(git 폴더의 gate.lock). 끝난 뒤 다시 실행한다")

    def __exit__(self, *exc):
        self.file.close()
