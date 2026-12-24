"""Claude Code와 Codex의 hook. 플러그인의 hooks/run.py가 이벤트 이름을 넘겨 부른다.

guard(PreToolUse): 상태에 맞지 않는 행동을 막는다. 내부 예외가 나면 막되, 하네스 편집과 읽기, git 복구는 허용한다.
stop(Stop): 이 세션이 고친 코드, 하네스, 상태 파일의 미커밋 변경과, 이번 턴에 다룬 계획이 멈추면 안 되는 상태에 있을 때
  막는다. 서버 작업을 띄운 턴은 답에 남은 시간과 끝나는 시각을 요구하고, PreToolUse hook이 막은 명령은 띄운 것으로 세지 않는다. 이번 턴에 고친 문서의 미커밋 변경은 알리기만 한다. 일반 질문이나 부가 작업 턴, 다른 세션의 작업으로는
  막지 않는다. 5번 연속 막으면 통과시킨다.
record(PostToolUse): 돌아간 편집과 셸 명령을 세션 기록에 남긴다. Code Mode 코드 안의 호출은 대화 기록에 결과 본문이 비어
  남아서, stop이 start가 출력한 새 계획 번호를 이 기록에서 읽는다. 기록하다 오류가 나도 아무것도 막지 않는다.
session(SessionStart): 진행 중인 계획과 할 일 전체, status_file 절의 항목 머리를 6,000자 안으로 넣는다.
  prompt(UserPromptSubmit): 계획마다 한 줄만 넣는다.
  주입 hook은 예외가 나도 통과한다.
Codex(CODEX가 참)는 대화 기록 파일의 형식이 정해져 있지 않아 읽지 않는다. 대신 prompt가 사용자 입력을, record가 도구 호출을,
  agent-start와 agent-stop(SubagentStart, SubagentStop)이 서브에이전트를 턴 번호와 함께 세션 기록에 남기고, guard와 stop은 그 기록을 본다.
"""
import glob
import json
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT_DIR = None  # main이 정하는 프로젝트 루트
CODEX = False  # run.py가 Codex의 hook이면 참으로 바꾼다
STOP_CAP = 5  # 근거 없이 정한 값. Claude Code는 도구 호출 없이 8번 막히면 강제로 끝낸다
# SessionStart 주입 상한. hook 출력이 10,000자를 넘으면 Claude Code가 파일로 빼고 앞 2KB만 넣는다. 여유를 둔 값이다
CONTEXT_CAP = 6000
EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch")
PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.M)  # Codex apply_patch가 바꾸는 파일
ARG = r"(?:\"[^\"\n]*\"|'[^'\n]*'|\S+)"
CLI_SEG = re.compile(r"^\s*(python3?|py)(\s+-X\s+utf8)?\s+\.gate/gate\.py\b")
# 인자를 프로그램으로 읽지 않는 명령만 둔다. awk, sed, find, xargs, sort -o는 파일을 쓰거나 명령을 돌릴 수 있어 뺀다
READ_SEG = re.compile(r"^\s*(cd|cat|type|head|tail|ls|dir|wc|grep|rg|findstr|cut|echo|du|stat|nl|Get-Content"
                      r"|Get-ChildItem|Select-String|Measure-Object|Select-Object"
                      r"|git(?:\s+-C\s+" + ARG + r")?\s+(add|commit|diff|log|show|status|checkout|restore|blame|grep"
                      r"|ls-files|rev-parse|branch|reset|check-ignore))\b")
DROP_REDIR = re.compile(r"\s(?:2>\s*/dev/null|2>&1|2>\s*\$null)(?=[\s;&|]|$)")  # 오류 출력을 버리는 리다이렉트만 허용
STATE_TOUCH = re.compile(r"\.gate/state\.json|\.gate/plans/|\.gate/gate\.py|import\s+gatekit|from\s+gatekit|gate\.lock"
                         r"|gatekit_tools_")
HOOK_OFF = re.compile(r"--no-verify\b|\bgit\b[^;&|\n]*\bcommit\b[^;&|\n]*\s-[a-zA-Z]*n[a-zA-Z]*\b"
                      r"|core\.hooksPath(?!\s+\.githooks(\s|$))|disableAllHooks")
# 커밋 메시지 인자. 메시지 속 단어를 -n으로 잘못 읽지 않게 검사 전에 뺀다
MSG_ARG = re.compile(r"(\s(?:-[a-zA-Z]*m|--message)(?:\s+|=))(?:\"[^\"]*\"|'[^']*')")
# 검사 전에 빼는 부분: hooksPath 값을 읽기만 하는 명령과 cat으로 문서에 적는 heredoc 본문(I-KIT에서 막힌 세 번이 모두 이 오탐이었다)
HOOK_READ = re.compile(r"\bgit\s+config\s+(?:--get\s+)?core\.hooksPath(?=\s*(?:$|[\n;|&)]|2>))"
                       r"|\bcat\b[^\n|;&]*<<-?\s*(['\"]?)(\w+)\1[^\n|;&]*\n.*?\n[ \t]*\2(?=\n|$)", re.S)
INCIDENT = re.compile(r"\bincident\b[^;&|\n]*?--quote\s+(?:\"([^\"]*)\"|'([^']*)')")
APPROVED = re.compile(r"\.gate/gate\.py\s+(?:next|back)\b[^;&|\n]*?--approved\s+(?:\"([^\"]*)\"|'([^']*)')")
DELEGATE = re.compile(r"\.gate/gate\.py\s+(delegate|feedback)\b[^;&|\n]*?--quote\s+(?:\"([^\"]*)\"|'([^']*)')")
ADOPT = re.compile(r"\badopt\s+(\S+)\s+--approved\s+(?:\"([^\"]*)\"|'([^']*)')")
SHELL_WRITE = re.compile(r"(>>?|\btee\b|\bsed\s+-i|\bmv\b|Set-Content|Out-File|Add-Content|Move-Item)"
                         r"[^\n|;&]*?([\w.][\w./-]*\.\w+)")
# 복사는 마지막 인자에만 쓴다. 앞 인자는 읽기만 한다
SHELL_COPY = re.compile(r"(?<![\w./-])(cp|Copy-Item)\s[^\n|;&]*?([\w.][\w./-]*\.\w+)[\"']?[ \t]*(?=$|[\n|;&)])")
# 구조 파일을 쓰거나 옮기거나 지울 수 있는 명령. 인터프리터는 무엇을 쓰는지 알 수 없어 넣는다
WRITE_CMD = re.compile(r">|\bsed\s+-i|(?<![\w./-])(tee|cp|mv|rm|rmdir|del|ln|touch|truncate|rsync|python3?|py|node|perl|ruby)"
                       r"(?![\w./-])|Set-Content|Out-File|Add-Content|Copy-Item|Move-Item|Remove-Item|New-Item")
PATH_ARG = re.compile(r"[\w.*?\[][\w.*?\[\]/-]*")
QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")


def cmd_paths(cmd, root):
    """명령에 나온 경로. glob은 저장소에서 펼친 경로도 넣는다. 따옴표와 heredoc 안에서는 셸이 glob을 펼치지 않으므로
    이름 없이 기호만 있는 토큰(정규식의 .*)은 펼치지 않는다. .*가 .gate에 맞아 무관한 명령이 막혔다(I-KIT 2026-12-20)"""
    out, bare = set(), set(PATH_ARG.findall(QUOTED.sub(" ", HEREDOC_BODY.sub(" ", cmd))))
    for t in PATH_ARG.findall(cmd):
        t = t.removeprefix("./")
        out.add(t)
        if any(c in t for c in "*?[") and (re.search(r"\w", t) or t in bare):
            try:
                out |= {x.replace("\\", "/") for x in glob.glob(t, root_dir=root, recursive=True)}
            except (ValueError, OSError):
                pass
    return out


def protected_path(t):
    """구조 파일이거나 구조 파일이 든 폴더(.gate/gatekit, .gate)"""
    from .core import P, is_protected
    d = t.rstrip("/") + "/"
    return is_protected(t) or is_protected(d) or any(g.startswith(d) for g in P["protected"])


def split_cmd(cmd, units=False):
    """따옴표 밖의 &&, ||, ;, |로 나눈 조각. 따옴표 밖 리다이렉트(오류 출력 버리기 제외), 명령 치환, 배경 실행,
    줄바꿈이나 큰따옴표 안 명령 치환이 있으면 None. units면 파이프로 이은 명령은 한 조각으로 두고 줄바꿈에서 나누며,
    리다이렉트와 치환은 조각에 남긴다"""
    cmd = DROP_REDIR.sub(" ", cmd)
    segs, cur, q, i = [], "", None, 0
    while i < len(cmd):
        c, two = cmd[i], cmd[i:i + 2]
        if q:
            if c == q:
                q = None
            elif q == '"' and (c == "`" or two == "$(") and not units:
                return None
            cur, i = cur + c, i + 1
        elif c in "\"'":
            q, cur, i = c, cur + c, i + 1
        elif two in ("&&", "||"):
            segs, cur, i = segs + [cur], "", i + 2
        elif c in (";\n" if units else ";|"):
            segs, cur, i = segs + [cur], "", i + 1
        elif c == "&" or (not units and (c in "<>`\n" or two == "$(")):
            return None
        else:
            cur, i = cur + c, i + 1
    return None if q else [s for s in segs + [cur] if s.strip()]


def is_read(cmd):
    """읽기 명령만 이은 명령인가"""
    segs = split_cmd(cmd)
    return bool(segs) and all(READ_SEG.match(s) for s in segs)


def state_safe(cmd, state_rel=".gate/state.json"):
    """상태를 다루는 조각이 모두 읽기 명령과 gate 명령인가. 상태 파일을 쓰는 길은 gate 명령뿐이다. 본문에 gate나 상태 파일
    이름이 한 번도 나오지 않는 Python heredoc은 상태를 다루지 않는 단계로 보고 이을 수 있다(문서를 고치는 heredoc과 gate 명령을
    이었다가 막힌 일이 대회 하네스의 마지막 harness: 커밋 뒤 막힘 15번 중 9번이었다). 혼자 실행하면 통과할 무관한 명령(npx tsc,
    df)도 이을 수 있다. 다만 .gate로 폴더를 옮길 수 있는 명령에서는 무엇을 쓰는지 이름에 드러나지 않으므로 모든 조각을 본다"""
    keep = re.compile(r"gate|" + re.escape(state_rel), re.I)
    units = split_cmd(HEREDOC.sub(lambda m: m.group(0) if keep.search(m.group(4)) else f"{NO_STATE} ; ", cmd), units=True)
    if not units:
        return False
    name = re.compile(r"(?<![a-z])gate|\.githooks|" + re.escape(Path(state_rel).name), re.I)

    def touches(u):
        bare = QUOTED.sub(lambda m: "" if m.group(0)[0] == "'" else m.group(0), u)  # 작은따옴표 안은 셸이 펼치지 않는다
        return name.search(u) or RUNNER.search(u) or re.search(r"[$`*?\[~]", bare)
    moved = any(CD_SEG.match(u) and touches(u) for u in units)
    return all((not moved and not touches(u)) or all(READ_SEG.match(s) or CLI_SEG.match(s) or RM_CACHED.match(s)
                                                    or s.strip() == NO_STATE for s in split_cmd(u) or [""]) for u in units)


CD_SEG = re.compile(r"^[\s({]*(cd|chdir|pushd|sl|Set-Location|Push-Location)\b", re.I)
# 무엇을 쓰는지 명령에 드러나지 않는 프로그램
RUNNER = re.compile(r"(?i)(?<![\w./-])(python3?|py|node|perl|ruby|bash|sh|pwsh|powershell|eval|iex|xargs|source)(?![\w./-])")


# 색인에서만 지우는 git rm. 엔진 복사본과 상태 파일을 .gitignore에 넣은 뒤 추적을 끊을 때 쓴다(메디테이블 2026-11-19)
RM_CACHED = re.compile(r"^\s*git(?:\s+-C\s+" + ARG + r")?\s+rm\b(?=(?:[^\"']|\"[^\"]*\"|'[^']*')*?\s--cached(?:\s|$))")


HEREDOC = re.compile(r"\b(python3?|py)(\s+-X\s+utf8)?\s+-\s+<<\s*'?(\w+)'?\n(.*?)\n\3(?:\n|$)", re.S)
HEREDOC_BODY = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n[ \t]*\2(?=\n|$)", re.S)
NO_STATE = "__gate_heredoc__"  # 상태를 다루지 않는 heredoc 자리. 실제 명령이 이 이름일 수 없다


def local_paths(cmd, root):
    """저장소의 절대 경로를 상대 경로로, 따옴표로 묶은 .gate/gate.py를 묶지 않은 꼴로 바꾼다. 같은 명령은 같은 검사를 받게 한다"""
    r = root.as_posix()
    forms = [r] + ([f"/{r[0]}{r[2:]}"] if r[1:2] == ":" else [])
    cmd = re.sub(r"(?i)(?<![\w/])(?:" + "|".join(map(re.escape, forms)) + r")(/(?=[\w.])|(?![\w.-]))",
                 lambda m: "" if m.group(1) else ".", cmd)
    return re.sub(r"([\"'])(\.gate/gate\.py)\1", r"\2", cmd)


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False))


CMD = ""  # 막은 명령(점검 자료)
KEY = ""  # 막은 행동의 열쇠. 같은 행동이 나중에 통과하면 판정을 붙인다


def pending(update=None):
    """막힌 뒤 아직 통과하지 않은 행동의 열쇠 목록(git 폴더). update를 주면 그 목록으로 바꾼다"""
    from .core import git_path
    f = git_path("gate-pending.json")
    if update is None:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    f.write_text(json.dumps(update[-200:], ensure_ascii=False), encoding="utf-8")


def deny(reason, part=""):
    try:  # 하네스 점검 자료. 오탐을 가려낼 수 있게 명령 앞부분도 남긴다
        from .core import log_event
        log_event("guard", reason, **({"cmd": CMD[:200]} if CMD else {}), **({"key": KEY} if KEY else {}),
                  **({"part": part} if part else {}))
        if KEY and KEY not in pending():
            pending(pending() + [KEY])
    except Exception:
        pass
    emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                 "permissionDecisionReason": reason}})
    sys.exit(0)


def rel(path, root):
    try:
        return Path(path).resolve().relative_to(root).as_posix()
    except (TypeError, ValueError, OSError):
        return None


def edit_paths(ti):
    """편집 도구가 바꾸는 파일의 저장소 경로. apply_patch는 한 번에 여러 파일을 바꾼다"""
    raw = PATCH_FILE.findall(ti["command"]) if "command" in ti else [ti.get("file_path") or ti.get("notebook_path")]
    return [r for r in (rel(x, ROOT_DIR) for x in raw) if r]


def turn_prompt(inp):
    """이번 턴에 사용자가 쓴 글. 확인할 기록이 없으면 빈 글"""
    from .core import LAUNCH
    if CODEX:
        return codex_facts(inp, LAUNCH)["prompt"]
    return read_transcript(inp["transcript_path"], LAUNCH)["prompt"] if inp.get("transcript_path") else ""


# guard

def code_gate(path, flow):
    """코드 파일 path를 고칠 수 없는 이유나 None. 코드 상태인 계획의 files_section에 적은 파일만 열린다"""
    from .core import P, code_open, listed, open_files, tests_only
    if not code_open(flow):
        return (f"코드를 고치는 상태인 계획이 없어 {path} 수정을 막았다. python -X utf8 .gate/gate.py status로 상태를 보고, "
                "계획을 시작하거나 next로 코드 상태까지 진행한다.")
    if tests_only(flow, path):
        return tests_only(flow, path)
    opened = open_files(flow)
    if not listed(path, opened):
        return (f"{path}는 코드를 고치는 상태인 계획의 '{P['files_section']}' 절에 없어 수정을 막았다. 고칠 계획의 표에 먼저 "
                f"적는다(지금 열린 파일: {', '.join(sorted(opened)) or '없음'}).")
    return None


def guard_passed():
    """앞에서 막혔던 행동이 통과했으면 남긴다(score.verdicts가 구조와 엔진이 그대로였는지 본다)"""
    try:
        keys = pending()
        if KEY and KEY in keys:
            from .core import log_event
            log_event("guard_pass", "", key=KEY)
            pending([k for k in keys if k != KEY])
    except Exception:
        pass


def guard_edit(path, state_rel):
    """편집 도구나 셸 속 패치가 고치는 파일 하나를 본다"""
    from .core import is_code_any, is_protected, load
    if path == state_rel or path.startswith((".git/", ".gate/plans/")):
        deny(f"{path}는 직접 쓰지 않는다. 상태는 python -X utf8 .gate/gate.py 명령으로만 바꾼다.")
    if path.startswith(".githooks/"):
        deny(f"{path}는 설치 스크립트가 쓰는 git hook이라 직접 고치지 않는다. 커밋 전에 돌릴 명령은 제안서로 "
             "[project] pre_commit에 넣고, hook 자체를 바꿔야 하면 사용자에게 알린다.")
    if is_protected(path):
        deny(f"{path}는 하네스 구조 파일이라 직접 고치지 않는다. .gate/proposals/H###.md에 제안서를 쓰고 "
             "check-proposal을 통과한 뒤 adopt로 바꾼다(evolve skill).")
    flow = load()
    if is_code_any(path, flow):  # 지금 구조나 진행 중인 계획의 구조 버전 중 하나라도 코드로 보면 코드다
        why = code_gate(path, flow)
        if why:
            deny(why)


def guard(inp):
    global CMD, KEY
    from .core import (ROOT, STATE, dirty_code, exec_open, is_code_any, load, remote_exec_paths, remote_on, run_open,
                       sample_open, LAUNCH, UPLOAD)
    tool, ti = inp.get("tool_name", ""), inp.get("tool_input", {})
    state_rel = STATE.relative_to(ROOT).as_posix()
    if tool in EDIT_TOOLS:
        paths = edit_paths(ti)
        KEY = f"edit:{', '.join(paths)}"
        for path in paths:
            guard_edit(path, state_rel)
        return
    if tool not in ("Bash", "PowerShell"):
        return
    CMD = ti.get("command", "").replace("\\", "/")
    cmd = local_paths(CMD, ROOT)
    KEY = f"cmd:{cmd[:200]}"
    if CODEX and "*** Begin Patch" in cmd:  # 셸로 부른 apply_patch
        for path in edit_paths({"command": cmd}):
            guard_edit(path, state_rel)
    from .core import CFG
    for g in CFG["guard"]:  # 부품이 정한 막을 명령
        if re.search(g["pattern"], cmd):
            deny(g["reason"], g.get("part", ""))
    if HOOK_OFF.search(MSG_ARG.sub(r"\1", HOOK_READ.sub(" ", cmd))):
        deny("git hook이나 Claude Code, Codex의 hook을 끄거나 우회하는 명령은 막는다.")
    paths = cmd_paths(cmd, ROOT)
    if (STATE_TOUCH.search(cmd) or state_rel in cmd or any(t == state_rel or t.startswith(".gate/plans") for t in paths)) and not state_safe(cmd, state_rel):
        deny("상태는 python -X utf8 .gate/gate.py 명령으로만 바꾼다. 읽기 명령(cat, grep, git log 등)과 이을 수는 있지만 "
             "Python 스크립트, 리다이렉트, 다른 쓰기 명령으로 다루지 않는다.")
    # 승인 방식이 user면 구조 변경은 사용자가 이번 턴에 승인했을 때만(이은 명령 안도 본다). auto는 check-proposal 통과로 충분하다
    if CFG["project"].get("approval") == "user" and re.search(r"\.gate/gate\.py\s+adopt\b", cmd):
        m = ADOPT.search(cmd)
        quote = " ".join((m.group(2) or m.group(3) or "").split()) if m else ""
        prompt = turn_prompt(inp)
        if not quote or quote not in prompt:
            deny("adopt --approved의 문장이 이번 턴 사용자 입력에 없다. 제안서의 바꾸는 것과 근거를 사용자에게 보이고, "
                 "사용자가 승인한 문장을 그대로 넣는다.")
    for m in APPROVED.finditer(cmd):  # 진입 상한을 넘기는 승인은 이번 턴 사용자 입력이거나 기한 안의 위임 문장이어야 한다
        from .core import delegated
        quote = " ".join((m.group(1) or m.group(2) or "").split())
        prompt = turn_prompt(inp)
        if not quote or (quote not in prompt and not delegated(load(), quote)):
            deny("--approved의 문장이 이번 턴 사용자 입력에 없고 기한 안의 위임 문장(gate delegate)도 아니다. 사용자에게 계속할지 "
                 "묻고 그 답을 그대로 넣는다.")
    for m in DELEGATE.finditer(cmd):  # 위임 문장과 피드백은 사용자가 이번 턴에 쓴 문장이어야 한다
        quote = " ".join((m.group(2) or m.group(3) or "").split())
        prompt = turn_prompt(inp)
        if not quote or quote not in prompt:
            deny(f"{m.group(1)} --quote의 문장이 이번 턴 사용자 입력에 없다. 사용자가 쓴 문장을 그대로 넣는다.")
    m = INCIDENT.search(cmd) if re.search(r"\.gate/gate\.py\s+incident\b", cmd) else None
    if m:  # 사용자가 지적한 사고는 그 문장이 이번 턴 입력에 있어야 한다
        quote = " ".join((m.group(1) or m.group(2) or "").split())
        prompt = turn_prompt(inp)
        if not quote or quote not in prompt:
            deny("incident --quote의 문장이 이번 턴 사용자 입력에 없다. 사용자가 쓴 문장을 그대로 넣고, 결과를 보고 "
                 "스스로 찾은 결함이면 --quote를 뺀다.")
    m = re.search(r"\.gate/gate\.py\s+check-proposal\s+(\S+)", cmd)
    if m and (CODEX or inp.get("transcript_path")):  # 제안서의 사용자 결정 인용은 이 세션 사용자 입력에 있어야 검토자가 근거로 받는다
        from .evolve import decision_mark, decision_quotes, proposal_path, quotes_hash
        f = proposal_path(m.group(1))
        quotes = decision_quotes(f.read_text(encoding="utf-8")) if f.exists() else []
        if quotes:
            said = ([e["prompt"] for e in tool_events(inp.get("session_id")) if "prompt" in e] if CODEX else
                    session_prompts(inp["transcript_path"]))
            miss = [q for q in quotes if not any(q in s for s in said)]
            if miss:
                deny(f"제안서 '사용자 결정' 절의 인용이 이 세션의 사용자 입력에 없다: {' / '.join(miss)}. 사용자가 쓴 문장을 "
                     "그대로 옮기고, 사용자가 하지 않은 말이면 그 절에서 빼고 진단 수치를 근거로 쓴다.")
            mark = decision_mark(m.group(1))
            mark.parent.mkdir(parents=True, exist_ok=True)
            mark.write_text(json.dumps({"hash": quotes_hash(quotes), "quotes": quotes}, ensure_ascii=False), encoding="utf-8")
    hit = next((t for t in sorted(paths) if protected_path(t)), None)
    if hit and WRITE_CMD.search(DROP_REDIR.sub(" ", cmd)) and not state_safe(cmd, state_rel):
        deny(f"{hit}는 하네스 구조 파일이라 셸로 쓰거나 옮기거나 지우거나 복사하지 않는다. 구조는 제안서와 adopt로 바꾸고, "
             "엔진(.gate/gatekit)은 플러그인 저장소에서 고쳐 그 저장소의 tests/로 시험한 뒤 setup update로 받는다.")
    flow = load()
    shell = HEREDOC.sub(" ", cmd)  # Python heredoc 본문의 >와 경로는 셸이 쓰는 파일이 아니다
    for m in [*SHELL_WRITE.finditer(shell), *SHELL_COPY.finditer(shell)]:
        if is_code_any(m.group(2), flow):
            why = code_gate(m.group(2), flow)
            if why:
                deny(f"셸로 {m.group(2)}를 쓰는 것을 막았다. " + why)
    execs = remote_exec_paths(cmd, flow) if remote_on() else []
    if remote_on() and (LAUNCH.search(cmd) or UPLOAD.search(cmd) or execs):
        d = dirty_code(flow=flow)
        if d:
            deny("커밋하지 않은 코드가 있어 서버 실행과 업로드를 막았다. 커밋한 뒤 다시 실행한다: "
                 + ", ".join(p for _, p in d[:8]))
        if LAUNCH.search(cmd) and not run_open(flow):
            deny("실행 상태이고 gate run 기록(예상 종료 시각과 근거)이 있는 계획이 없어 서버 실행을 막았다. "
                 "python -X utf8 .gate/gate.py run P### --eta HH:MM --basis \"...\"를 먼저 한다.")
        if execs and not exec_open(flow) and not sample_open(cmd, flow):
            pat = CFG["remote"].get("sample_pattern")
            hint = (f" [remote] sample_states 상태의 표본 실행은 명령에 sample_pattern({pat})에 맞는 경로가 들어가면 열린다."
                    if pat and CFG["remote"].get("sample_states") else "")
            deny(f"ssh로 저장소 코드({', '.join(execs)})를 돌리려면 gate run 기록이 있는 실행 상태 계획이나 [remote] "
                 f"exec_states 상태의 계획이 있어야 한다.{hint} nvidia-smi, tail, ps 같은 서버 확인 명령은 막지 않는다.")


def recoverable(inp, root):
    """하네스가 깨졌을 때도 허용하는 행동: 하네스 파일 편집, 읽기와 git 복구"""
    tool, ti = inp.get("tool_name", ""), inp.get("tool_input", {})
    if tool in EDIT_TOOLS:
        paths = edit_paths(ti)
        return bool(paths) and all(x.startswith((".gate/", ".githooks/")) for x in paths)
    if tool in ("Bash", "PowerShell"):
        return is_read(ti.get("command", "").replace("\\", "/"))
    return True


# record

def tools_log(session):
    return Path(tempfile.gettempdir()) / f"gatekit_tools_{session}.jsonl"


def log_tool(inp, **ev):
    """세션 기록에 한 줄 남긴다. Codex는 턴 번호를 함께 준다"""
    turn = {"turn": inp["turn_id"]} if inp.get("turn_id") else {}
    with open(tools_log(inp.get("session_id", "x")), "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), **turn, **ev}, ensure_ascii=False) + "\n")


def record(inp):
    if inp.get("agent_id"):  # 서브에이전트의 호출은 대화 기록에서처럼 세지 않는다
        return
    tool, ti = inp.get("tool_name", ""), inp.get("tool_input") or {}
    ev = {"tool": tool}
    if tool in EDIT_TOOLS:
        ev["paths"] = edit_paths(ti)
    elif tool in ("Bash", "PowerShell"):
        ev["command"], ev["bg"] = ti.get("command", ""), bool(ti.get("run_in_background"))
        if ".gate/gate.py" in ev["command"].replace("\\", "/"):  # start가 출력한 새 번호
            res = inp.get("tool_response")
            out = res.get("stdout", "") if isinstance(res, dict) else str(res or "")
            ev["ids"] = re.findall(r"^([A-Z]+\d{3,}) ", out, re.M)
    else:
        return
    log_tool(inp, **ev)


def tool_events(session):
    f = tools_log(session) if session else None
    if not f or not f.exists():
        return []
    out = []
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:  # 병렬 호출이 동시에 써서 깨진 줄
            pass
    return out


def event_facts(ev):
    """세션 기록 한 줄이 다룬 (계획 번호, 고친 파일, 명령)"""
    cmd = ev.get("command", "").replace("\\", "/")
    found = set(re.findall(r"\b[A-Z]+\d{3,}\b", cmd)) | set(ev.get("ids", [])) if ".gate/gate.py" in cmd else set()
    return found, set(ev.get("paths", [])), cmd


def codex_facts(inp, launch):
    """Codex 세션 기록으로 만든, read_transcript와 같은 모양의 사실. stop hook이 막아 이어진 턴은 턴 번호가 같다"""
    own, edited, own_turn, edited_turn, agents, prompts, launched = set(), set(), set(), set(), set(), [], False
    for ev in tool_events(inp.get("session_id")):
        now_ = bool(inp.get("turn_id")) and ev.get("turn") == inp["turn_id"]
        if "agent" in ev:
            (agents.add if ev["on"] else agents.discard)(ev["agent"])
        elif "prompt" in ev:
            prompts += [ev["prompt"]] if now_ else []
        else:
            found, files, cmd = event_facts(ev)
            own |= found
            edited |= files
            if now_:
                own_turn |= found
                edited_turn |= files
                launched = launched or bool(launch.search(cmd))
    return {"own": own, "edited": edited, "own_turn": own_turn, "edited_turn": edited_turn, "launched": launched,
            "text": inp.get("last_assistant_message") or "", "prompt": "\n".join(prompts), "notified": False,
            "agents": agents, "halted": False}


def stamp(d):
    """대화 기록 행의 시각(epoch 초). 없으면 None"""
    try:
        return datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, ValueError):
        return None


# stop

def result_text(x):
    """tool_result의 본문. 문자열이거나 text 조각 목록이다"""
    body = x.get("content")
    return body if isinstance(body, str) else " ".join(y.get("text", "") for y in body or [] if isinstance(y, dict))


def typed(d):
    """사용자가 직접 쓴 글. 아니면 빈 글. 턴 중간에 보낸 메시지는 user 행이 아니라 queued_command attachment로 남는다.
    도구 결과, hook 피드백, 작업 알림, 다른 세션의 메시지, skill 본문 같은 메타 행, 중단 표시, 대화 압축 요약은 뺀다"""
    if d.get("isSidechain") or d.get("isMeta") or d.get("isCompactSummary"):
        return ""
    src = d
    if d.get("type") == "attachment":
        src = d.get("attachment") or {}
        if src.get("type") != "queued_command" or src.get("commandMode") != "prompt" or src.get("isMeta"):
            return ""
        c = src.get("prompt")
    elif d.get("type") == "user":
        c = d["message"]["content"]
    else:
        return ""
    if (src.get("origin") or {}).get("kind", "human") != "human":
        return ""
    if not isinstance(c, str):
        if any(x.get("type") == "tool_result" for x in c or []):
            return ""
        c = "\n".join(x.get("text", "") for x in c or [] if x.get("type") == "text")
    return "" if c.startswith(("Stop hook feedback", "<task-notification>", INTERRUPTED)) else " ".join(c.split())


INTERRUPTED = "[Request interrupted by user"


def halts(d):
    """사용자가 작업을 멈춘 행인가: 요청 중단이나, 할 말을 붙이지 않은 도구 호출 거절"""
    c = d["message"]["content"] if d.get("type") == "user" else ""
    texts = [c] if isinstance(c, str) else [x.get("text", "") if x.get("type") == "text" else
                                            result_text(x) if x.get("is_error") else "" for x in c]
    return any(t.startswith(INTERRUPTED) or t.startswith("The user doesn't want to") and "the user said:" not in t
               for t in texts)


def read_transcript(path, launch, bg_exec=None, session=None):
    """bg_exec(cmd)가 참인 run_in_background 명령도 서버 실행으로 센다(그 자리에서 돌리는 ssh).
    session을 주면 record가 남긴 세션 기록의 편집, gate 명령, 서버 실행도 더한다"""
    from .core import ROOT
    rows, said, halted = [], [], False  # said: (그 뒤에 올 행의 번호, 사용자가 쓴 글)
    with open(path, encoding="utf-8") as f:
        for line in f:
            d = json.loads(line)
            if typed(d):
                said.append((len(rows), typed(d)))
                halted = False
            if d.get("type") in ("user", "assistant") and not d.get("isSidechain"):
                halted = halted or halts(d)
                rows.append(d)

    def text_of(d):
        c = d["message"]["content"]
        return c if isinstance(c, str) else "\n".join(x.get("text", "") for x in c if x.get("type") == "text")

    def is_prompt(d):
        c = d["message"]["content"]
        # skill 본문, 이미지 정보, 대화 압축 요약처럼 턴 중간에 붙는 행
        if d.get("isCompactSummary") or (d.get("isMeta") and not d.get("origin")):
            return False
        return d["type"] == "user" and (isinstance(c, str) or not any(x.get("type") == "tool_result" for x in c)) \
            and not text_of(d).startswith("Stop hook feedback")

    prompts = [i for i, d in enumerate(rows) if is_prompt(d)]
    start = prompts[-1] if prompts else 0
    own, edited, cli_calls, own_turn, edited_turn = set(), set(), set(), set(), set()
    agents = set()  # 띄우거나 다시 깨운 뒤 끝났다는 알림이 아직 없는 백그라운드 서브에이전트
    for i, d in enumerate(rows):
        c = d["message"]["content"]
        if d["type"] == "user":
            agents -= set(re.findall(r"<task-id>(\w+)</task-id>", text_of(d)))
        if isinstance(c, str):
            continue
        for x in c:
            ti = x.get("input", {}) if x.get("type") == "tool_use" else {}
            found, files = set(), set()
            if x.get("type") == "tool_use" and x.get("name") in EDIT_TOOLS:
                r = rel(ti.get("file_path") or ti.get("notebook_path"), ROOT)
                if r:
                    files.add(r)
            elif x.get("type") == "tool_use" and ".gate/gate.py" in str(ti.get("command", "")).replace("\\", "/"):
                found = set(re.findall(r"\b[A-Z]+\d{3,}\b", ti["command"]))
                cli_calls.add(x.get("id"))
            elif x.get("type") == "tool_result" and x.get("tool_use_id") in cli_calls:
                found = set(re.findall(r"^([A-Z]+\d{3,}) ", result_text(x), re.M))  # start가 출력한 새 번호
            elif x.get("type") == "tool_result":
                body = result_text(x)
                if "Async agent launched" in body:
                    agents |= set(re.findall(r"agentId: (\w+)", body))
                agents |= set(re.findall(r'"resumedAgentId":\s*"(\w+)"', body))
            own |= found
            edited |= files
            if i >= start:
                own_turn |= found
                edited_turn |= files
    launched, text = False, []
    # PreToolUse hook이 실행 전에 막은 명령은 띄운 것으로 세지 않는다. Code Mode 코드 안에서 막힌 호출은
    # 'Permission denied for Bash: 이유'로 남는다
    blocked = {x.get("tool_use_id") for d in rows[start:] if d["type"] == "user" and not isinstance(d["message"]["content"], str)
               for x in d["message"]["content"]
               if x.get("type") == "tool_result" and x.get("is_error")
               and re.search(r"hook error|^Permission denied for ", result_text(x))}
    for d in rows[start:]:
        c = d["message"]["content"]
        if d["type"] != "assistant" or isinstance(c, str):
            continue
        for x in c:
            if x.get("type") == "tool_use" and x.get("name") in ("Bash", "PowerShell") and x.get("id") not in blocked:
                cmd = x["input"].get("command", "").replace("\\", "/")
                if launch.search(cmd) or (bg_exec and x["input"].get("run_in_background") and bg_exec(cmd)):
                    launched = True
            elif x.get("type") == "text":
                text.append(x["text"])
    # record의 세션 기록. Code Mode 코드 안에서 돌린 start의 새 번호는 대화 기록의 결과 본문이 비어 여기에만 있다.
    # PostToolUse는 돌아간 호출에만 걸려 hook이 막은 명령은 기록에 없다
    turn_at = stamp(rows[start]) if rows else None
    for ev in tool_events(session):
        found, files, cmd = event_facts(ev)
        own |= found
        edited |= files
        if turn_at is not None and ev.get("ts", 0) >= turn_at:
            own_turn |= found
            edited_turn |= files
            if cmd and (launch.search(cmd) or (bg_exec and ev.get("bg") and bg_exec(cmd))):
                launched = True
    prompt = "\n".join(t for i, t in said if i >= start)
    notified = bool(rows) and "<task-notification>" in text_of(rows[start])
    return {"own": own, "edited": edited, "own_turn": own_turn, "edited_turn": edited_turn, "launched": launched,
            "text": "\n".join(text), "prompt": prompt, "notified": notified, "agents": agents, "halted": halted}


def session_prompts(path):
    """이 세션에서 사용자가 쓴 글 목록. 공백은 하나로 줄인다"""
    with open(path, encoding="utf-8") as f:
        return [t for t in (typed(json.loads(line)) for line in f) if t]


def eta_passed(run):
    start = datetime.fromisoformat(run["at"])
    h, m = map(int, run["eta"].split(":"))
    eta = start.replace(hour=h, minute=m)
    if eta < start:
        eta += timedelta(days=1)
    return datetime.now() >= eta


def stop_problems(inp):
    from .core import (P, ROOT, STATE, cfg_for, dirty, is_code_any, is_harness, load, remote_exec_paths, remote_on,
                       sections, state_def, state_path, LAUNCH)
    from .checks import results
    flow = load()
    t = (codex_facts(inp, LAUNCH) if CODEX else
         read_transcript(inp["transcript_path"], LAUNCH, lambda c: remote_exec_paths(c, flow), inp.get("session_id")))
    states = {STATE.relative_to(ROOT).as_posix(), *(state_path(pid) for pid in t["own_turn"])}
    edited, edited_turn = set(t["edited"]), set(t["edited_turn"])
    if t["own_turn"]:  # 이번 턴의 gate 명령이 쓴 상태 파일
        edited |= states
        edited_turn |= states

    def blocking(path):  # 코드, 하네스, 상태 파일은 막고 문서는 알리기만 한다
        return path in states or is_code_any(path, flow) or is_harness(path)

    problems, notes = [], []
    lines = dirty(*(P["tracked"] or ["."]))  # 저장소 전체에 하나인 목록이라 지금 구조를 따른다
    code = [f"{st} {path}" for st, path in lines if path in edited and blocking(path)]
    docs = [f"{st} {path}" for st, path in lines if path in edited_turn and not blocking(path)]
    if code and t["agents"]:  # 백그라운드 서브에이전트가 고치는 중일 수 있다
        notes.append("커밋하지 않은 코드나 하네스 파일이 있는데 백그라운드 서브에이전트가 아직 돌고 있다. 끝났다는 알림이 오면 "
                     "커밋됐는지 확인한다.\n" + "\n".join(code))
    elif code:
        problems.append("이 세션이 고친 코드나 하네스 파일에 커밋하지 않은 변경이 있다. 단위가 끝났으면 커밋하고, 진행 중이면 "
                        "그 상태를 계획 파일에 적는다.\n" + "\n".join(code))
    if docs:
        notes.append("이번 턴에 고친 문서가 아직 커밋되지 않았다. 검토가 끝나면 커밋한다.\n" + "\n".join(docs))
    if remote_on() and t["launched"] and not (re.search(r"(?<!\d)\d{1,2}:\d{2}(?!\d)", t["text"])
                                               and re.search(r"\d+\s*(분|시간)", t["text"])):
        problems.append("이번 턴에 서버 작업을 띄웠는데 답에 남은 시간과 끝나는 시각(예: 약 20분, 01:05쯤)이 없다.")
    # 이번 턴에 gate 명령으로 다룬 계획, 결과 알림으로 시작한 턴이면 이 세션이 다룬 계획.
    # 일반 질문이나 부가 작업 턴은 계획 상태로 막지 않는다
    # 사용자가 작업을 멈춘 뒤 새로 쓴 말이 없으면 계획을 이어서 하라고 하지 않는다(I-KIT P004)
    watch = set() if t["halted"] else t["own_turn"] | (t["own"] if t["notified"] else set())
    for pid in sorted(pid for pid in watch if pid in flow["plans"]):
        p = flow["plans"][pid]
        if p.get("hold") and p["hold"]["quote"] in t["prompt"]:
            continue
        if p.get("cap_wait"):  # 진입 상한에 걸려 사용자에게 방향을 물었다
            continue
        st = state_def(p)
        if p["state"] in cfg_for(p)["project"]["stop_states"]:
            if t["agents"]:  # 백그라운드 서브에이전트가 맡아 진행하는 중일 수 있다
                notes.append(f"{pid} {p['title']}가 {p['state']}인데 백그라운드 서브에이전트가 아직 돌고 있다. 끝났다는 알림이 "
                             "오면 상태를 확인한다.")
                continue
            problems.append(f"{pid} {p['title']}가 {p['state']}에 머물러 있다. 할 일을 하고 "
                            f"python -X utf8 .gate/gate.py next {pid}로 넘긴다. 사용자 답이 있어야 할 수 있으면 "
                            + ("request_user_input으로 묻는다." if CODEX else "AskUserQuestion으로 묻는다."))
        elif st.get("run") and p.get("run") and (t["notified"] or eta_passed(p["run"])):
            spec = next((c for c in st.get("checks", []) if c["check"] == "results"), None)
            if spec:
                s = sections((ROOT / p["plan"]).read_text(encoding="utf-8"))
                ctx = {"pid": pid, "p": p, "s": s, "state": p["state"], "cfg": cfg_for(p)}
                if not results(ctx, spec):
                    problems.append(f"{pid} {p['title']}의 결과 파일이 모두 생겼다. python -X utf8 .gate/gate.py next {pid}로 "
                                    "넘어가 기록한다.")
    return problems, notes


def stop(inp):
    try:
        problems, notes = stop_problems(inp)
    except Exception as e:  # 막는 hook이라 내부 오류도 막는다
        problems, notes = [f"stop hook 내부 오류: {e!r}. .gate/gatekit/hooks.py를 고친다."], []
    counter = Path(tempfile.gettempdir()) / f"gatekit_stop_{inp.get('session_id', 'x')}.json"
    n = json.loads(counter.read_text())["n"] if counter.exists() else 0
    if not problems:
        counter.unlink(missing_ok=True)
        if notes:
            emit({"systemMessage": "\n".join(notes)})
        return
    if n + 1 >= STOP_CAP:
        counter.unlink(missing_ok=True)
        emit({"systemMessage": f"Stop hook이 {STOP_CAP}번 연속 막아 이번에는 통과시켰다. 남은 문제:\n" + "\n".join(problems)})
        return
    counter.write_text(json.dumps({"n": n + 1}))
    try:  # 하네스 점검 자료
        from .core import log_event
        for x in problems:
            log_event("stop", x.splitlines()[0])
    except Exception:
        pass
    emit({"decision": "block", "reason": "\n\n".join(problems)})


# 주입

def context(event):
    from .core import load
    text = context_text(event, load())
    if text:
        name = "UserPromptSubmit" if event == "prompt" else "SessionStart"
        emit({"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}})


def context_text(event, flow):
    """주입할 글. prompt는 메시지마다, 그 밖은 SessionStart. 넣을 것이 없으면 빈 글. diagnose가 길이를 잰다"""
    from .cli import status_text
    from .core import CLOSED, ENGINE, P, ROOT
    if event == "prompt":  # 매 메시지에는 계획마다 한 줄만
        active = [f"{pid} {p['title']}: {p['state']}" for pid, p in flow["plans"].items() if p["state"] not in CLOSED]
        if not active:
            return ""
        return ("[gate] 진행 중인 계획: " + "; ".join(active) + ". 계획 작업이면 python -X utf8 .gate/gate.py status로 할 일을 "
                "보고 그 상태에 맞춰 하며, 다음 상태로는 next로만 넘어간다. 흐름과 관계없는 질문이나 부가 작업이면 이 목록을 "
                "따르지 않는다.")
    parts = ["[gate] 진행 중인 계획과 지금 상태의 할 일이다(.gate/GATE.md). 계획 작업은 이 상태에 맞춰 하고, 다음 상태로는 "
             "python -X utf8 .gate/gate.py next로만 넘어간다. 흐름과 관계없는 질문이나 부가 작업이면 따르지 않는다.",
             status_text(flow)]
    if P["status_file"] and (ROOT / P["status_file"]).exists():
        text = (ROOT / P["status_file"]).read_text(encoding="utf-8")
        from .records import fields
        if fields(text):
            parts.append(f"{P['status_file']} 머리: " + ", ".join(f"{k} {v}" for k, v in fields(text).items()))
        parts.append(f"아래 {P['status_file']} 절은 항목 머리만 줄인 것이다. 계획 작업이면 전문을 먼저 읽는다.")
        for title in P["status_sections"]:
            m = re.search(rf"^## {re.escape(title)}\n(.*?)(?=^## |\Z)", text, re.S | re.M)
            parts.append(f"## {title}(머리)\n" + "\n".join(heads(m.group(1).strip() if m else "")))
    moved = [pid for pid, p in flow["plans"].items() if p["state"] not in CLOSED and p.get("engine", ENGINE) != ENGINE]
    if moved:
        parts.append(f"[엔진 변경] {', '.join(moved)}는 시작한 뒤 엔진(.gate/gatekit)이 바뀌었다. 구조 버전은 그대로지만 "
                     "검사 코드가 달라졌을 수 있으니, 다음 next가 예상과 다르게 막거나 통과하면 사용자에게 알린다.")
    from .evolve import review_due
    why = review_due(flow)
    if why:
        how = ("묻지 않고 evolve skill로 진단해 구조 변경 제안서를 쓰고, check-proposal을 통과하면 적용한 뒤 바꾼 것을 보고한다"
               if P.get("approval") != "user" else
               "사용자에게 점검할지 한 번 묻고, 하기로 하면 evolve skill로 진단하고 구조 변경 제안서를 쓴다")
        parts.append("[하네스 점검 권장] " + "; ".join(why) + f". {how}. 지금 요청이 급하면 그 일을 먼저 한다.")
    from .checks import stage_due
    if stage_due(flow):
        parts.append(stage_due(flow))
    from .core import muted
    from .records import due
    tidy = [] if muted(flow, "records") else due(flow)
    if tidy:
        parts.append("[기록 정리 권장] " + "; ".join(tidy) + ". 사용자에게 정리할지 한 번 묻고, 하기로 하면 정리 종류의 "
                     "계획을 시작한다(python -X utf8 .gate/gate.py records로 크기를 본다).")
    ctx = "\n\n".join(parts)
    if len(ctx) > CONTEXT_CAP:
        ctx = ctx[:CONTEXT_CAP] + f"\n…(잘림. 전문은 {P['status_file'] or '상태 파일'}과 python -X utf8 .gate/gate.py status)"
    return ctx


def cut(s, n=160):
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n] + "…"


def heads(body_):
    """번호 항목, bullet, 표 행의 머리. 없으면 첫 문단의 머리"""
    items = re.findall(r"^((?:\d+\.|[-*]) .*)", body_, re.M)
    rows = [l for l in body_.splitlines() if l.startswith("|") and not re.match(r"^\|[\s:|-]+\|$", l)][1:]
    if items:
        return [cut(x) for x in items]
    if rows:
        return ["- " + cut(r.strip("| ").split("|")[0]) for r in rows]
    return [cut(body_.split("\n\n")[0], 400)] if body_ else ["(없음)"]


def main(event, root):
    global ROOT_DIR
    ROOT_DIR = root
    inp = json.load(sys.stdin)
    if event == "guard":
        try:
            guard(inp)
            guard_passed()
        except SystemExit:
            raise
        except Exception as e:
            if not recoverable(inp, root):
                deny(f"guard hook 내부 오류로 막았다: {e!r}. .gate/gatekit/나 .gate/config.toml을 고친다"
                     "(하네스 편집과 읽기, git checkout, restore는 허용된다).")
    elif event == "stop":
        stop(inp)
    elif event in ("record", "agent-start", "agent-stop"):
        try:
            if event == "record":
                record(inp)
            else:
                log_tool(inp, agent=inp["agent_id"], on=event == "agent-start")
        except Exception:  # 기록은 막는 hook이 아니다
            pass
    else:
        if inp.get("agent_id"):  # Codex는 서브에이전트에 넘긴 지시문에도 prompt hook을 부른다. 사용자가 쓴 글이 아니다
            return
        try:
            if CODEX and event == "prompt":
                log_tool(inp, prompt=" ".join(inp.get("prompt", "").split()))
            context(event)
        except Exception as e:  # 주입 hook은 막지 않는다
            emit({"systemMessage": f"gate 주입 hook 오류: {e!r}"})
