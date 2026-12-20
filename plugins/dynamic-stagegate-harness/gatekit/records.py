"""기록의 수명: 닫힌 계획 보관, 계획 색인, 현재 상태 문서의 필드와 항목, 정리 점검 자료.

기록은 쌓이되 에이전트와 엔진이 한 번에 읽는 양은 늘지 않게 한다. state.json에는 진행 중인 계획과 최근에 닫힌
계획만 두고 나머지는 state-archive.jsonl로 옮긴다. 계획 파일은 자리를 바꾸지 않고 색인에 한 줄씩 남긴다.
"""
import json
import re

from .core import CFG, CLOSED, GATE_DIR, P, PLAN_STATE, ROOT, bullets, plan_states, sections

ARCHIVE = GATE_DIR / "state-archive.jsonl"
DEFAULTS = {
    "current_max": 10000,   # 현재 상태 문서(status_file) 글자 수 상한
    "archive_file": "",     # 현재 상태 문서에서 닫힌 항목을 옮기는 문서
    "index": "",            # 계획 색인 파일. 비우면 만들지 않는다
    "index_items": [],      # 색인에 옮길 계획 파일 항목. "절: 항목" 꼴
    "progress": {},         # 기능 표. {item = "절: 항목", levels = [낮은 확인부터 높은 확인까지], rest = "절: 항목"(남은 일)}
    "ledgers": [],          # 덧붙이기만 하는 기록(실험 기록, 결정 문서)
    "item_id": "",          # 현재 상태 문서 항목의 고정 ID 정규식(예: "\\[(S\\d{3})\\]")
    "keep_closed": 10,      # state.json에 남겨 둘 닫힌 계획 수. 근거 없이 정한 값
    "events_keep": 500,     # 막힌 기록에 남겨 둘 줄 수. 넘으면 성적으로 접는다. 근거 없이 정한 값
    "cleanup_every": 10,    # 마지막 정리 뒤 이만큼 계획이 닫히면 정리를 권한다. 근거 없이 정한 값
    "supersedes": "",       # 원장의 새 항목이 옛 항목을 가리키는 줄의 정규식(그 줄의 따옴표 속 문구가 든 앞 제목이 대체된다)
    "superseded": "",       # 원장의 옛 항목이 스스로 대체됐다고 적는 줄의 정규식
    "context_recent": 30,   # 검토 발췌에 첫 줄까지 넣는 최근 제목 수. 0이면 모두. 근거 없이 정한 값
}
REC = DEFAULTS | CFG.get("records", {})


def archived():
    """보관한 닫힌 계획. 번호 → 계획 기록"""
    if not ARCHIVE.exists():
        return {}
    out = {}
    for line in ARCHIVE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            d = json.loads(line)
            out[d.pop("id")] = d
    return out


def all_plans(flow):
    """보관한 계획과 동료의 계획까지 모두"""
    return archived() | (plan_states() if PLAN_STATE.is_dir() else {}) | flow["plans"]


def closed_at(p):
    return p["entered"][p["state"]]["ts"]


def settle(flow):
    """닫힌 계획 가운데 오래된 것을 보관 파일로 옮기고 색인을 다시 쓴다. 옮긴 번호 목록"""
    closed = sorted((pid for pid, p in flow["plans"].items() if p["state"] in CLOSED),
                    key=lambda pid: closed_at(flow["plans"][pid]))
    # 함께 쓰는 저장소는 계획마다 파일이 따로라 옮기지 않는다. 한 보관 파일에 덧붙이면 사람마다 충돌한다
    moved = [] if P["shared"] else closed[:max(0, len(closed) - REC["keep_closed"])]
    if moved:
        with open(ARCHIVE, "a", encoding="utf-8", newline="\n") as f:
            for pid in moved:
                f.write(json.dumps({"id": pid} | flow["plans"].pop(pid), ensure_ascii=False) + "\n")
    write_index(flow)
    return moved


def level_of(value, levels):
    """항목 값이 시작하는 확인 수준의 차례. 정한 값으로 시작하지 않으면 -1"""
    return next((i for i, x in enumerate(levels) if re.match(re.escape(x) + r"(?!\w)", value)), -1)


def feature_rows(plans, texts):
    """기능마다 한 줄: 진행 중인 계획, 마지막으로 끝난 계획, 가장 높은 수준으로 확인한 마지막 계획과 그 뒤에 끝난 계획 수, 남은 일.
    수준 하나로 합치면 작은 계획이 수준을 낮추거나, 확인한 뒤 바뀐 코드까지 확인한 것으로 보인다"""
    prog, groups = REC["progress"], {}
    for pid, p in plans.items():
        name = feature_of(texts[pid])
        if name and p["state"] != "ABANDONED":
            groups.setdefault(name, []).append(pid)
    if not groups:
        return []

    def item(pid, key):
        sec, _, name = key.partition(":")
        return bullets(sections(texts[pid]).get(sec.strip(), [])).get(name.strip(), "").replace("|", "/")
    out = ["## 기능", "", "| 기능 | 진행 중 | 마지막으로 끝난 계획 |" + (" 확인 | 남은 일 |" if prog else ""),
           "|---|---|---|" + ("---|---|" if prog else "")]
    for name, pids in sorted(groups.items()):
        done = sorted((pid for pid in pids if plans[pid]["state"] == "DONE"), key=lambda pid: closed_at(plans[pid]))
        row = [name, ", ".join(sorted(set(pids) - set(done))) or "없음", done[-1] if done else "없음"]
        if prog:
            got = [level_of(item(pid, prog["item"]), prog["levels"]) for pid in done]
            best = max(got, default=-1)
            last = max((i for i, g in enumerate(got) if g == best), default=0)
            after = len(done) - 1 - last
            row.append("기록 없음" if best < 0 else f"{prog['levels'][best]} {done[last]}" + (f", 그 뒤 끝난 계획 {after}개" if after else ""))
            row.append(item(done[-1], prog["rest"]) if done and prog.get("rest") else "")
        out.append("| " + " | ".join(row) + " |")
    return [*out, "", "## 계획", ""]


def feature_of(text):
    """계획 파일 머리의 '- 기능:' 값"""
    m = re.search(r"^- 기능:[ \t]*(.*)$", text.split("\n## ")[0], re.M)
    return m.group(1).strip().replace("|", "/") if m else ""


def write_index(flow):
    """닫힌 계획마다 한 줄. 계획 파일 경로는 바꾸지 않는다. 상태 기록에 없는 계획(다른 컴퓨터에서 닫은 계획)의 행은 그대로 둔다"""
    if not REC["index"]:
        return
    items = [tuple(x.strip() for x in s.split(":", 1)) for s in REC["index_items"]]
    cols = [i for _, i in items] + ["기능"]
    plans, lines = all_plans(flow), {}
    texts = {pid: read(p["plan"]) for pid, p in plans.items()}
    rows = ["# 계획 색인", "", *feature_rows(plans, texts), "| 계획 | 제목 | 종류 | 결과 | 닫은 때 | " + " | ".join(cols) + " |", "|---|---|---|---|---|" + "---|" * len(cols)]
    for line in read(REC["index"]).splitlines():
        m = re.match(rf"\| ({re.escape(P['plan_prefix'])}\d+) \|", line)
        if m and m.group(1) not in plans:
            lines[m.group(1)] = line
    for pid, p in plans.items():
        if p["state"] not in CLOSED:
            continue
        s = sections(texts[pid])
        cells = [bullets(s.get(sec, [])).get(item, "").replace("|", "/") for sec, item in items]
        cells.append(feature_of(texts[pid]))
        lines[pid] = (f"| {pid} | {p['title'].replace('|', '/')} | {p['kind']} | {'끝남' if p['state'] == 'DONE' else '그만둠'} | "
                      f"{p['entered'][p['state']]['at'][:10]} | " + " | ".join(cells) + " |")
    rows += [line for _, line in sorted(lines.items())]
    out = ROOT / REC["index"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")


# 현재 상태 문서

def fields(text):
    """문서 머리의 필드. 첫 줄이 ---면 다음 ---까지의 '이름: 값' 줄"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return out
        k, sep, v = line.partition(":")
        if sep:
            out[k.strip()] = v.strip()
    return {}


def read(rel):
    f = ROOT / rel if rel else None
    return f.read_text(encoding="utf-8") if f and f.exists() else ""


def item_ids(text):
    return set(re.findall(REC["item_id"], text)) if REC["item_id"] else set()


def cited(text, cfg=None):
    """문서가 인용한 참조: 계획 번호와 [review] cite 패턴에 맞는 것"""
    pats = [re.escape(P["plan_prefix"]) + r"\d{3,}"] + list((cfg or CFG)["review"].get("cite", []))
    return {m.group(0) for pat in pats for m in re.finditer(rf"(?<![A-Za-z0-9]){pat}(?![A-Za-z0-9])", text)}


def resolves(ref, flow, ledger_text):
    """참조가 풀리는가. 계획 번호는 계획 기록이나 계획 파일이 있으면, 그 밖의 참조는 ledger 문서에 있으면 풀린다"""
    if re.fullmatch(re.escape(P["plan_prefix"]) + r"\d{3,}", ref):
        return ref in all_plans(flow) or (ROOT / P["plans_dir"] / f"{ref}.md").exists()
    return ref in ledger_text


def survey(flow):
    """정리 전후에 견줄 자료: 문서 크기, 항목 ID, 현재 상태 문서와 보관 문서가 인용한 참조 가운데 풀리는 것"""
    cur, arc = read(P["status_file"]), read(REC["archive_file"])
    ledger_text = "\n".join(read(x) for x in REC["ledgers"])
    refs = sorted(r for r in cited(cur + "\n" + arc) if resolves(r, flow, ledger_text))
    state = ROOT / P["state_file"]
    return {"current_chars": len(cur), "archive_chars": len(arc), "state_bytes": state.stat().st_size if state.exists() else 0,
            "open_plans": sum(p["state"] not in CLOSED for p in flow["plans"].values()),
            "kept_closed": sum(p["state"] in CLOSED for p in flow["plans"].values()), "archived": len(archived()),
            "items": sorted(item_ids(cur)), "refs": refs}


def report(flow):
    s = survey(flow)
    lines = [f"- 현재 상태 문서 {P['status_file'] or '(없음)'}: {s['current_chars']}자(상한 {REC['current_max']}자), "
             f"항목 ID {len(s['items'])}개",
             f"- 보관 문서 {REC['archive_file'] or '(없음)'}: {s['archive_chars']}자",
             f"- 상태 파일: {s['state_bytes']}바이트, 진행 중인 계획 {s['open_plans']}개, 남겨 둔 닫힌 계획 {s['kept_closed']}개, "
             f"보관한 계획 {s['archived']}개",
             f"- 풀리는 참조: {len(s['refs'])}개"]
    return lines + [f"- 정리를 권하는 이유: {'; '.join(due(flow)) or '없음'}"]


def due(flow):
    """기록 정리를 권할 이유"""
    why = []
    n = len(read(P["status_file"]))
    if n > REC["current_max"]:
        why.append(f"{P['status_file']}가 {n}자다(상한 {REC['current_max']}자)")
    last = max((closed_at(p) for p in all_plans(flow).values() if p["state"] == "DONE" and p.get("survey")), default=0)
    closed = sum(1 for p in all_plans(flow).values() if p["state"] in CLOSED and closed_at(p) > last)
    if P["status_file"] and closed >= REC["cleanup_every"]:
        why.append(f"마지막 정리 뒤 계획 {closed}개가 닫혔다")
    return why
