---
name: gate
description: .gate/config.toml이 있는 프로젝트에서 작업을 state machine으로 진행하는 방법. 그런 프로젝트에서 코드를 고치거나 실험, 기능, 버그 수정을 시작할 때, hook이 행동을 막았을 때, "gate", "stagegate", "state machine", "상태 머신", "next", "계획 파일"을 말할 때 쓴다.
---

# stagegate state machine으로 일하기

이 프로젝트의 작업은 계획 파일과 상태 경로로 진행한다. 지금 구조는 `.gate/config.toml`에 있고(부품 `.gate/parts`와 `.gate/local.toml`을 조립한 결과다) `python -X utf8 .gate/gate.py describe`가 지금 경로를 보여 준다. 명령과 원칙은 `.gate/GATE.md`, 프로젝트 목적은 `.gate/PROFILE.md`에 있다.

## 작업 시작

1. `python -X utf8 .gate/gate.py status`로 진행 중인 계획과 할 일을 본다. SessionStart hook이 같은 내용을 넣고, 메시지마다 계획 목록이 한 줄씩 들어온다.
2. 흐름과 관계없는 질문, 조사, 문서 초안 같은 부가 작업은 계획 없이 바로 한다. 하네스는 코드 편집과 계획 상태 진행에만 걸린다.
3. 사용자가 할 일을 적어만 두라고 하면(예: "바로 하지 말고 플랜에 기록해둬", "다음에 이어서 할게") `start`하지 않는다. 계획 폴더(기본 `plans/`)의 `BACKLOG.md`에 할 일마다 사용자가 말한 내용과 날짜를 적고 커밋한 뒤, 어디에 적었는지 알린다. 진행 중인 계획의 요구사항을 바꾸는 말이면 그 계획 파일에 적는다. 사용자가 하자고 하면 그때 `start`하고, 계획 파일로 옮긴 항목은 `BACKLOG.md`에서 지운다.
4. 새 작업은 종류를 골라 시작한다. `python -X utf8 .gate/gate.py start --kind <종류> --title "<제목>"`. 제목은 무엇을 하는 작업인지만 15자 안팎의 명사구로 쓰고(예: "자막 편집·검색 개선"), 세부 내용은 계획 파일에 쓴다. 앞 계획에서 이어지면 `--from P###`, 오래 이어 만드는 기능(편집기, 홈 화면)의 일이면 `--feature <기능>`(계획 색인에 이미 있는 기능이면 같은 이름을 쓴다), 종류의 선택 상태를 켜려면 `--with <선택>`.
5. 출력된 할 일대로 계획 파일을 채운다. 절 제목과 bullet 항목은 틀 그대로 두고 지우지 않는다.
6. 코드 파일은 고치기 전에 계획의 files_section 표에 적는데, 기능 경로는 "변경 파일" 표에, 실험 경로는 "행 조건 대조표"의 구현 파일 칸에 적는다. guard와 pre-commit이 코드 상태인 계획의 표에 있는 파일만 연다. 이미지나 소리 같은 바이너리 파일은 `app/assets/sounds/*.mp3`처럼 폴더와 확장자로 묶어 한 행에 적을 수 있고, 코드 파일은 하나씩 적는다.

## 상태 진행

- 다음 상태로는 `python -X utf8 .gate/gate.py next P###`로만 넘어간다. 실패하면 빠진 항목이 나오므로 그것을 채운다.
- 검토가 필요한 상태(config.toml에 review가 있는 상태)에서는 사용자에게 묻지 않고 `next P### --review`를 붙인다.
- 조건을 못 채우면 `back P### <상태> --why "..." --defect <분류>`로 돌아간다. 분류는 되돌아가는 원인이고 logic(코드 논리), data(데이터 형태나 누수), resource(시간, 메모리, 디스크), env(실행 환경), plan(계획이나 판정 기준) 중 하나다. 돌아갈 수 있는 상태는 `describe`에 나온다.
- 통과한 뒤에 결함이 드러나면 `incident --defect <분류> --plan P### --state <드러난 상태> --note "..."`로 남긴다. 실행 결과가 무효였거나 사용자가 결함을 지적했을 때다. 사용자가 지적했으면 그 문장을 `--quote`에 그대로 넣는다.
- 사용자가 하네스의 동작(막힘, 안내, 검토, 제안)을 고치라고 하거나 거절하면 `feedback --kind correction|reject --target <부품, 상태, 검사, H###> --quote "<사용자 문장>"`로 남긴다. 작업 결과의 결함 지적은 feedback이 아니라 incident다. 넘긴 상태의 절이 바뀌었다고 막히면, 잘못 고친 것은 되돌리고 고쳐야 맞는 것은 그 상태로 돌아가 다시 넘긴다.
- 같은 상태에 max_visits번 들어와 멈추면 사용자에게 방향을 묻는다. 계속하기로 하면 같은 명령에 `--approved "<사용자 답 문장>"`을 붙여 다시 실행하고, 구조 문제면 evolve skill을 쓰고, 그만두면 abandon한다. 사용자가 남은 기간의 판단을 맡기면 그 문장을 `delegate --quote "<문장>" --until <날짜>`로 적어 두고 기한까지 `--approved`에 쓴다.
- 실행 상태(run = true)에서 오래 걸리는 작업을 띄우기 전에 `run P### --eta HH:MM --basis "<근거>"`를 적고, 답에 남은 시간과 끝나는 시각을 쓴다. 실행을 적거나 결과 파일이 생긴 뒤에는 앞에서 넘긴 절(판정 경계, eval 케이스)이 고정되어 back으로 다시 넘겨도 바뀌지 않는다. 새 기준이 필요하면 `start --from P###`로 새 계획을 잇는다.
- 실행 상태에 들어간 뒤 계획의 코드를 고치면 결과가 검사받은 코드에서 나왔다고 볼 수 없어 막힌다. 코드 상태로 back해 다시 지난 뒤 다시 실행한다.
- 사용자가 이번 턴에 멈추라고 하면 그 문장을 `hold P### --quote "<문장>"`으로 적는다. 스스로 멈추려고 쓰지 않는다.
- 그만둘 때는 사용자와 정한 뒤 `abandon P### --why "..."`.
- 테스트만 쓰는 상태(describe에 edit=tests로 나오는 TESTFIRST, REPRO, EVALSET 같은 상태)에서는 테스트 파일만 고치고 커밋한다. 구현 코드는 다음 상태로 넘긴 뒤에 쓴다.
- 할 일이 코드 작성을 서브에이전트에 맡기라고 하면 Claude Code에서는 Agent 도구에 할 일에 적힌 model과 effort를 주고, Codex에서는 spawn_agent를 쓴다. 프롬프트에는 계획 파일 경로, 통과시킬 명령, "변경 파일" 표에 없는 파일과 테스트 파일은 고치지 말라는 조건을 넣는다. 커밋과 `next`는 메인 세션이 돌아온 변경을 확인한 뒤 한다.
- 코드 조사, 긴 테스트 실행, 로그 분석을 서브에이전트에 맡길 때는 긴 내용을 파일에 남기고 위치와 결론만 돌려 달라고 적는다. 사용자와의 대화, 요구사항 결정, 결과 확인, 커밋, `next`는 메인 세션이 한다.
- 계획에 "진행 메모" 절이 있으면 실패한 시도와 이유, 정한 것, 다음 할 일을 생길 때마다 적는다. 압축된 뒤에도 status와 SessionStart에 나온다. `next`가 상태를 넘길 때 비우므로, 뒤 상태에서도 필요한 내용은 그 전에 맞는 절로 옮긴다.
- 먼저 쓴 테스트, 재현 테스트, 고정한 eval 케이스를 고쳐야 하면 고친 파일과 이유를 "테스트 수정" 표에 쓴다. 테스트를 통과시키려고 기대값을 구현에 맞춰 바꾸지 않는다.
- 종류의 상한을 벗어났다고 막히면 계획의 파일을 줄여서 맞추지 않는다. 사용자에게 알리고 abandon한 뒤 맞는 종류로 `start --from P###`해서 잇는다.

## hook이 막았을 때

- 막은 이유가 출력된다. 이유대로 상태를 진행하거나 커밋한다. `--no-verify`, `core.hooksPath` 변경, 상태 파일 직접 편집으로 피하지 않는다.
- 상태 파일(.gate/state.json)은 gate 명령만 쓴다. git add, commit, checkout, restore는 허용된다. 파일이 커서 읽거나 diff로 열지 말고 `status`나 `diagnose`를 쓴다. gate 명령은 읽기 명령(cat, grep, git log 등)이나 상태와 관계없는 명령(npx tsc, df)과 이을 수 있지만, Python 스크립트나 리다이렉트로 상태 파일을 다루면 막힌다.
- 구조(상태, 경로, 검사) 자체가 프로젝트와 맞지 않으면 우회하지 말고 evolve skill로 제안서를 써서 check-proposal을 거쳐 바꾼다(approval이 user이면 사용자 승인도 받는다). config.toml, parts, local.toml, parts.lock, history, gatekit은 guard가 직접 편집을 막는다.
- 하네스 파일(.gate/gatekit, config.toml, parts, local.toml, parts.lock, history, library, GATE.md, .githooks)을 바꾸는 커밋은 다른 파일과 섞지 않고 `harness:`로 시작한다.
- SessionStart가 하네스 점검을 권하면 approval이 auto(기본값)일 때는 묻지 않고 evolve skill로 점검해 적용한 뒤 바꾼 것을 보고한다. approval이 user이면 사용자에게 한 번 묻는다.
- `next`가 같은 상태의 검토가 연달아 FAIL했다고 알리면, 그 지적만 고쳐서 다시 넘긴다. 다음 검토는 그 지적이 고쳐졌는지만 본다. 고칠 때마다 더 세밀한 경계 사례가 새로 나온 것이었으면 계획을 마친 뒤 evolve skill로 검토 지시문이나 검사를 고친다.
- 사용자가 단계 전환이나 기록 정리를 미루기로 하면 결정 문서에 그 결정을 쓰고 `mute <stage|records> --until <날짜> --decision "<제목>"`으로 기한까지 끈다.
- SessionStart가 기록 정리를 권하면 사용자에게 한 번 묻고, 하기로 하면 `start --kind tidy`로 정리 계획을 시작한다. 닫힌 항목은 지우지 않고 보관 문서로 옮기며, 실험 기록과 결정 문서의 행은 지우지 않는다.
- 계획이 닫히면 계획 색인과 state-archive.jsonl이 바뀔 수 있다. 출력에 나오면 커밋하고, 상태 파일은 git이 추적할 때만(`git ls-files .gate/state.json`에 나올 때) 함께 커밋한다. `.gate/plans/`가 있으면 그 계획의 상태 파일(`.gate/plans/P###.json`)을 커밋한다.

## 보고

- 상태를 넘긴 턴의 답에는 넘긴 상태와 다음 상태의 할 일을 쓴다.
- 계획이 끝난 턴의 답에는 다음 작업을 새 세션에서 시작하라고 권한다.
- 기록이나 결정 절을 채운 턴의 답에는 그 절 내용을 옮겨 쓴다.
